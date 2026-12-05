# SPDX-License-Identifier: AGPL-3.0-or-later
"""Long work that answers at once and runs on, with a row that tells its state.

A request that starts long work (copying a campaign, an import) answers with
a row at once (202) and the work runs on a thread. Each app wrote the same
parts around it (zephyrex-rpg-wiki's campaign start): progress on the row, a
heartbeat so a reader can tell running from dead, and a stale check that
fails a job whose worker died with its process and undoes what it left.

- :class:`BackgroundJobMixinModel`: the row's fields (``state``, ``done`` /
  ``total``, ``step``, ``result``, ``error``, ``heartbeat_at``), mixed into
  the app's model as ``BackgroundJobMixinModel.Optional``.
- :func:`start_job`: runs ``work(job)`` on a daemon thread named
  ``job-<id>``, under a copy of the caller's context (requester, correlation
  id) with the request's deadline cleared; a second thread beats
  ``heartbeat_at`` every ``heartbeat_seconds`` until the work ends. What
  ``work`` returns becomes ``result`` (state ``done``). A :class:`JobError`
  it raises becomes ``error`` (state ``failed``); any other exception is
  logged, and the row says only that the job failed, with a reference to
  the log entry. Every row write goes through one lock.
- :func:`check_stale`: a ``running`` row whose last beat is older than
  ``stale_seconds`` and whose thread is not alive in this process is
  stale: it is marked ``failed`` and ``on_stale(row)`` (the app's undo)
  runs, its answer appended to the error. Call it from the job's GET and
  from a sweep. With several workers, a job running on another worker
  keeps beating, so it never looks stale.

Rows are written through ``write(fields)``, the app's own update (usually a
trusted manager's ``update(id=..., **fields)``), so the job's row is an
ordinary model with its own permissions.
"""

import contextvars
import threading
from datetime import datetime, timezone
from typing import Annotated, Any, Callable, Dict, Optional

from pydantic import Field

from zephyrex.lib.Logging import logger

RUNNING = "running"
DONE = "done"
FAILED = "failed"

HEARTBEAT_SECONDS = 20.0
STALE_SECONDS = 180.0

Write = Callable[[Dict[str, Any]], Any]

#: What a failed job's row says when the failure is not one meant for its reader.
FAILED_MESSAGE = "The job failed"


class JobError(Exception):
    """A job's failure meant for whoever reads its row: ``work`` (or an
    ``on_stale`` undo) raises it with a message written for them, and the
    row shows that message. Any other exception's text stays in the log (it
    can hold SQL, paths or a provider's answer); the row shows
    ``FAILED_MESSAGE`` and a reference to find the log entry by."""


def _reference() -> str:
    """The id tying a failed job's row to its log entry: the request's
    correlation id, or a fresh one."""
    from zephyrex.lib.RequestContext import get_correlation_id, mint_correlation_id

    return get_correlation_id() or mint_correlation_id()


class BackgroundJobMixinModel:
    """The fields of a background job's row (see the module doc)."""

    state: Annotated[str, Field(description="running, done or failed")]
    done: Annotated[Optional[int], Field(description="Steps finished")]
    total: Annotated[Optional[int], Field(description="Steps in all, when known")]
    step: Annotated[Optional[str], Field(description="What the job is doing now")]
    result: Annotated[
        Optional[Dict[str, Any]], Field(description="What the job made, once done")
    ]
    error: Annotated[Optional[str], Field(description="Why the job failed")]
    heartbeat_at: Annotated[
        Optional[datetime], Field(description="When the job last showed it was alive")
    ]

    class Optional:
        state: Annotated[Optional[str], Field(default=RUNNING)]
        done: Annotated[Optional[int], Field(default=None)]
        total: Annotated[Optional[int], Field(default=None)]
        step: Annotated[Optional[str], Field(default=None)]
        result: Annotated[Optional[Dict[str, Any]], Field(default=None)]
        error: Annotated[Optional[str], Field(default=None)]
        heartbeat_at: Annotated[Optional[datetime], Field(default=None)]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(moment: Optional[datetime]) -> Optional[datetime]:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def thread_name(job_id: Any) -> str:
    return f"job-{job_id}"


def is_running_here(job_id: Any) -> bool:
    """Whether the job's thread is alive in this process."""
    name = thread_name(job_id)
    return any(t.name == name and t.is_alive() for t in threading.enumerate())


class JobHandle:
    """What ``work`` gets: report progress on the row."""

    def __init__(self, job_id: Any, write: Write, lock: threading.Lock) -> None:
        self.id = job_id
        self._write = write
        self._lock = lock
        self.step: Optional[str] = None
        self.done: Optional[int] = None

    def write(self, **fields: Any) -> None:
        with self._lock:
            self._write(fields)

    def report(
        self,
        step: Optional[str] = None,
        done: Optional[int] = None,
        total: Optional[int] = None,
        **fields: Any,
    ) -> None:
        """Record progress (and any of the app's own fields) on the row."""
        if step is not None:
            self.step = step
            fields["step"] = step
        if done is not None:
            self.done = done
            fields["done"] = done
        if total is not None:
            fields["total"] = total
        fields["heartbeat_at"] = _now()
        self.write(**fields)


def start_job(
    job_id: Any,
    work: Callable[[JobHandle], Any],
    write: Write,
    *,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> threading.Thread:
    """Run ``work(job)`` on a daemon thread with a heartbeat (module doc).
    The row must exist (state ``running``) before this is called."""
    lock = threading.Lock()
    job = JobHandle(job_id, write, lock)
    stopped = threading.Event()

    def beat() -> None:
        while not stopped.wait(heartbeat_seconds):
            try:
                job.write(heartbeat_at=_now(), step=job.step)
            except Exception as exc:  # noqa: BLE001 - a missed beat is not fatal
                logger.warning(f"Job {job_id}: heartbeat failed: {exc}")

    def run() -> None:
        from zephyrex.database.RequestSessions import detach_request_sessions
        from zephyrex.lib.RequestContext import set_request_deadline_ms

        # The job outlives the request: neither its deadline nor its session
        # scope (closed when the request answers) applies.
        set_request_deadline_ms(None)
        detach_request_sessions()
        beater = threading.Thread(target=beat, name=f"{thread_name(job_id)}-beat")
        beater.daemon = True
        beater.start()
        try:
            outcome = work(job)
        except JobError as exc:
            stopped.set()
            _finish(job, FAILED, error=str(exc) or FAILED_MESSAGE)
            return
        except Exception:  # noqa: BLE001 - recorded on the row, without its detail
            reference = _reference()
            logger.exception("Job %s failed (reference %s)", job_id, reference)
            stopped.set()
            _finish(job, FAILED, error=f"{FAILED_MESSAGE} (reference {reference})")
            return
        stopped.set()
        _finish(
            job,
            DONE,
            result=(
                outcome
                if isinstance(outcome, dict) or outcome is None
                else {"value": outcome}
            ),
        )

    context = contextvars.copy_context()
    thread = threading.Thread(
        target=context.run, args=(run,), name=thread_name(job_id), daemon=True
    )
    thread.start()
    return thread


def _finish(job: JobHandle, state: str, **fields: Any) -> None:
    try:
        job.write(state=state, heartbeat_at=_now(), **fields)
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Job {job.id}: could not record {state}: {exc}")


def is_stale(row: Any, *, stale_seconds: float = STALE_SECONDS) -> bool:
    """A running job with no beat for ``stale_seconds`` and no live thread
    in this process."""
    if getattr(row, "state", None) != RUNNING:
        return False
    last = (
        _as_utc(getattr(row, "heartbeat_at", None))
        or _as_utc(getattr(row, "updated_at", None))
        or _as_utc(getattr(row, "created_at", None))
    )
    if last is None or (_now() - last).total_seconds() < stale_seconds:
        return False
    return not is_running_here(getattr(row, "id", None))


def check_stale(
    row: Any,
    write: Write,
    on_stale: Optional[Callable[[Any], str]] = None,
    *,
    stale_seconds: float = STALE_SECONDS,
) -> bool:
    """Fail ``row`` if it is stale and run ``on_stale(row)`` (the app's undo,
    answering what it did); True when it was. Safe to call on every read."""
    if not is_stale(row, stale_seconds=stale_seconds):
        return False
    last = _as_utc(getattr(row, "heartbeat_at", None)) or _as_utc(
        getattr(row, "updated_at", None)
    )
    stamp = last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else "its start"
    where = getattr(row, "step", None) or "its start"
    done, total = getattr(row, "done", None), getattr(row, "total", None)
    progress = f" ({done} of {total})" if done is not None and total else ""
    error = (
        f"The job stopped at {where}{progress}: no progress since {stamp}, "
        "its worker gone"
    )
    write({"state": FAILED, "error": error})
    if on_stale is not None:
        try:
            outcome = on_stale(row)
        except JobError as exc:
            outcome = f"undoing it failed ({exc})"
        except Exception:  # noqa: BLE001 - reported on the row, without its detail
            reference = _reference()
            logger.exception(
                "Job %s: undoing it failed (reference %s)",
                getattr(row, "id", None),
                reference,
            )
            outcome = f"undoing it failed (reference {reference})"
        if outcome:
            write({"error": f"{error}; {outcome}"})
    return True

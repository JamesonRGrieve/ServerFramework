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
- :class:`JobStore`: how the framework reaches the row: ``read()`` (the
  row as it stands), ``write(fields)`` and ``write_if(seen, fields)``, which
  writes only if the row has not changed since ``seen`` was read and
  answers whether it did. :meth:`JobStore.for_manager` builds all three
  from the app's manager (``write_if`` is an If-Match update, checked under
  the row lock), so the row is an ordinary model with its own permissions.
- :func:`start_job`: runs ``work(job)`` on a daemon thread named
  ``job-<id>``, under a copy of the caller's context (requester, correlation
  id) with the request's deadline cleared; a second thread beats
  ``heartbeat_at`` every ``heartbeat_seconds`` until the work ends. What
  ``work`` returns becomes ``result`` (state ``done``, ``error`` cleared).
  A :class:`JobError` it raises becomes ``error`` (state ``failed``); any
  other exception is logged, and the row says only that the job failed,
  with a reference to the log entry. Every row write goes through one lock.
  Given a :class:`JobStore`, the job reads its row after each beat: once
  the row is no longer ``running`` (a stale check failed it), the job's
  next ``report``/``write`` raises :class:`JobCancelled`, which ends it
  without writing an outcome, and its own outcome is written only while
  the row still says ``running``. Given a bare ``write``, none of that.
- :func:`check_stale`: a ``running`` row whose last beat is older than
  ``stale_seconds`` and whose thread is not alive in this process looks
  stale. Only this process's threads can be seen, so for a job on another
  worker an old beat is the only evidence, and a beat is a write: while
  writes stall (RPG dev, 2026-12-22: none from 21:31 to 21:37:55Z) a live
  job looks dead. So a stale row is failed in two steps, on two calls. The
  first writes the row's own last beat back to it, conditionally: when
  that lands, writes are reaching the row now, and the beat seen is
  remembered (in this process). A later call at least two heartbeats after
  that write, finding the same beat, fails the row with a write conditional
  on the row it read, and only when that write wins does ``on_stale(row)``
  (the app's undo) run, its answer appended to the error. Any beat, report
  or outcome written in between leaves the job alone. Call it from the
  job's GET and from a sweep.
"""

import contextvars
import threading
import time
from datetime import datetime, timezone
from typing import Annotated, Any, Callable, Dict, Optional, Tuple, Union

from pydantic import Field

from zephyrex.lib.Logging import logger

RUNNING = "running"
DONE = "done"
FAILED = "failed"

HEARTBEAT_SECONDS = 20.0
STALE_SECONDS = 180.0

Write = Callable[[Dict[str, Any]], Any]
Read = Callable[[], Any]
#: ``write_if(seen, fields)``: write ``fields`` only if the row has not
#: changed since ``seen`` was read; True when it was written.
WriteIf = Callable[[Any, Dict[str, Any]], bool]

#: How many tries a job's own outcome gets against concurrent writes to its row.
_FINISH_TRIES = 5

#: What a failed job's row says when the failure is not one meant for its reader.
FAILED_MESSAGE = "The job failed"


class JobError(Exception):
    """A job's failure meant for whoever reads its row: ``work`` (or an
    ``on_stale`` undo) raises it with a message written for them, and the
    row shows that message. Any other exception's text stays in the log (it
    can hold SQL, paths or a provider's answer); the row shows
    ``FAILED_MESSAGE`` and a reference to find the log entry by."""


class JobCancelled(Exception):
    """Raised in a job whose row is no longer ``running`` (a stale check
    failed it, and its undo may be removing what the job made): the job
    ends at its next ``report``/``write`` without writing an outcome."""


class JobStore:
    """How the framework reads and writes a job's row (module doc)."""

    def __init__(self, read: Read, write: Write, write_if: WriteIf) -> None:
        self.read = read
        self.write = write
        self.write_if = write_if

    @classmethod
    def for_manager(cls, manager: Callable[[], Any], job_id: Any) -> "JobStore":
        """The row ``job_id`` through the manager ``manager()`` builds (a
        fresh one per call, as each runs on its own thread): ``get``,
        ``update``, and an ``update`` held to the version ``seen`` carries
        (its ``updated_at``), which the database checks under the row lock.
        Any update stamps ``updated_at``, so a beat, a report or an outcome
        written since ``seen`` makes ``write_if`` answer False."""
        row_id = str(job_id)

        def read() -> Any:
            return manager().get(id=row_id)

        def write(fields: Dict[str, Any]) -> None:
            manager().update(id=row_id, **fields)

        def write_if(seen: Any, fields: Dict[str, Any]) -> bool:
            from zephyrex.lib.Preconditions import (
                PreconditionFailed,
                entity_etag,
                expect_versions,
                table_of,
            )

            current = manager()
            if table_of(current) is None:
                raise TypeError(f"{type(current).__name__} has no table to hold to")
            etag = entity_etag(seen)
            if etag is None:
                return False
            try:
                with expect_versions(current, {row_id: etag}, may_require=False):
                    current.update(id=row_id, **fields)
            except PreconditionFailed:
                return False
            return True

        return cls(read, write, write_if)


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
        self._cancelled = threading.Event()
        self.step: Optional[str] = None
        self.done: Optional[int] = None

    @property
    def cancelled(self) -> bool:
        """Whether the job's row is no longer ``running`` (module doc)."""
        return self._cancelled.is_set()

    def write(self, **fields: Any) -> None:
        """Write ``fields`` to the row; :class:`JobCancelled` once the row is
        no longer ``running``."""
        if self._cancelled.is_set():
            raise JobCancelled(f"Job {self.id} is no longer running")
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
    store: Union[JobStore, Write],
    *,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> threading.Thread:
    """Run ``work(job)`` on a daemon thread with a heartbeat (module doc).
    The row must exist (state ``running``) before this is called. ``store``
    is a :class:`JobStore`, or a bare ``write`` (then the job never learns
    its row was failed)."""
    rows: Optional[JobStore] = None
    if isinstance(store, JobStore):
        rows = store
        write: Write = store.write
    else:
        write = store
    lock = threading.Lock()
    job = JobHandle(job_id, write, lock)
    stopped = threading.Event()

    def beat() -> None:
        while not stopped.wait(heartbeat_seconds):
            try:
                job.write(heartbeat_at=_now(), step=job.step)
            except JobCancelled:
                return
            except Exception as exc:  # noqa: BLE001 - a missed beat is not fatal
                logger.warning(f"Job {job_id}: heartbeat failed: {exc}")
            if rows is not None and not stopped.is_set() and not _still_running(rows):
                logger.warning(
                    f"Job {job_id}: its row is no longer running; stopping the job"
                )
                job._cancelled.set()
                return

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
        except JobCancelled:
            stopped.set()
            logger.warning(f"Job {job_id}: stopped, its row no longer running")
            return
        except JobError as exc:
            stopped.set()
            _finish(job, rows, FAILED, error=str(exc) or FAILED_MESSAGE)
            return
        except Exception:  # noqa: BLE001 - recorded on the row, without its detail
            reference = _reference()
            logger.exception("Job %s failed (reference %s)", job_id, reference)
            stopped.set()
            _finish(
                job, rows, FAILED, error=f"{FAILED_MESSAGE} (reference {reference})"
            )
            return
        stopped.set()
        _finish(
            job,
            rows,
            DONE,
            error=None,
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


def _still_running(rows: JobStore) -> bool:
    """Whether the row still says ``running``; True when it cannot be read
    (a stalled read is not a reason to stop)."""
    try:
        return getattr(rows.read(), "state", None) == RUNNING
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Job row could not be read: {exc}")
        return True


def _finish(
    job: JobHandle, rows: Optional[JobStore], state: str, **fields: Any
) -> None:
    """Record the job's outcome: with a store, only while the row still
    says ``running`` (a row a stale check failed keeps its failure)."""
    fields = {"state": state, "heartbeat_at": _now(), **fields}
    if job.cancelled:
        logger.warning(f"Job {job.id}: ended as {state}; its row was already failed")
        return
    try:
        if rows is None:
            with job._lock:
                job._write(fields)
            return
        for _ in range(_FINISH_TRIES):
            row = rows.read()
            if getattr(row, "state", None) != RUNNING:
                logger.warning(
                    f"Job {job.id}: ended as {state}, but its row says "
                    f"{getattr(row, 'state', None)}; left as it is"
                )
                return
            with job._lock:
                if rows.write_if(row, fields):
                    return
        logger.error(f"Job {job.id}: could not record {state}: its row kept changing")
    except Exception as exc:  # noqa: BLE001
        logger.error(f"Job {job.id}: could not record {state}: {exc}")


def is_stale(row: Any, *, stale_seconds: float = STALE_SECONDS) -> bool:
    """A running job with no beat for ``stale_seconds`` and no live thread
    in this process."""
    if getattr(row, "state", None) != RUNNING:
        return False
    last = _last_sign(row)
    if last is None or (_now() - last).total_seconds() < stale_seconds:
        return False
    return not is_running_here(getattr(row, "id", None))


def _last_sign(row: Any) -> Optional[datetime]:
    """When the row last showed its job alive."""
    return (
        _as_utc(getattr(row, "heartbeat_at", None))
        or _as_utc(getattr(row, "updated_at", None))
        or _as_utc(getattr(row, "created_at", None))
    )


#: Rows this process found stale and proved writable: id -> (the beat seen,
#: when the proving write landed, on the monotonic clock).
_suspects: Dict[str, Tuple[Optional[datetime], float]] = {}
_suspects_lock = threading.Lock()


def _same_moment(a: Optional[datetime], b: Optional[datetime]) -> bool:
    """The same beat, read back: a database may keep less than a second's
    precision of the moment written."""
    if a is None or b is None:
        return a is b
    return abs((a - b).total_seconds()) < 1


def _forget(key: str) -> None:
    with _suspects_lock:
        _suspects.pop(key, None)


def check_stale(
    row: Any,
    store: JobStore,
    on_stale: Optional[Callable[[Any], str]] = None,
    *,
    stale_seconds: float = STALE_SECONDS,
    heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> bool:
    """Fail ``row`` (as just read) if it is stale, in two steps over two
    calls (module doc), and then run ``on_stale(row)`` (the app's undo,
    answering what it did); True when it was failed. ``heartbeat_seconds``
    is the job's beat interval. Safe to call on every read."""
    if not isinstance(store, JobStore):
        raise TypeError(
            "check_stale needs a JobStore (read, write, write_if): "
            "JobStore.for_manager(lambda: <manager>, <job id>)"
        )
    key = str(getattr(row, "id", None))
    if not is_stale(row, stale_seconds=stale_seconds):
        _forget(key)
        return False
    last = _last_sign(row)
    with _suspects_lock:
        suspect = _suspects.get(key)
    if suspect is None or not _same_moment(suspect[0], last):
        # Prove writes reach the row now, changing nothing it says: until
        # one lands, the missing beat may be a stalled write, not a death.
        try:
            proved = store.write_if(row, {"heartbeat_at": last})
        except Exception as exc:  # noqa: BLE001 - still unproven
            logger.warning(f"Job {key}: stale check could not write its row: {exc}")
            proved = False
        if proved:
            with _suspects_lock:
                _suspects[key] = (last, time.monotonic())
        return False
    if time.monotonic() - suspect[1] < 2 * heartbeat_seconds:
        return False
    stamp = last.strftime("%Y-%m-%dT%H:%M:%SZ") if last else "its start"
    where = getattr(row, "step", None) or "its start"
    done, total = getattr(row, "done", None), getattr(row, "total", None)
    progress = f" ({done} of {total})" if done is not None and total else ""
    error = (
        f"The job stopped at {where}{progress}: no progress since {stamp}, "
        "its worker gone"
    )
    try:
        failed = store.write_if(row, {"state": FAILED, "error": error})
    except Exception as exc:  # noqa: BLE001 - decided on a later call
        logger.warning(f"Job {key}: stale check could not fail its row: {exc}")
        return False
    _forget(key)
    if not failed:
        return False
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
            store.write({"error": f"{error}; {outcome}"})
    return True

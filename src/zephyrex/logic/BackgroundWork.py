# SPDX-License-Identifier: AGPL-3.0-or-later
"""Coroutines run on threads of their own, which shutdown can wait for.

A non-blocking hook, a queued email or an agent wake-up runs on its own
daemon thread and event loop, so the caller never waits for it; a sync
caller's cache call (``_cache_sync_run``) waits only up to its timeout and
then leaves its worker running. Each such job is tracked against the
``DatabaseManager`` it writes through (its *owner*), or as unowned work, so
that shutdown and ``dispose_all`` can wait for it, cancel what is still
running after a bounded time, and refuse new work once the owner is closed.
Untracked, a late job ran after its engine was disposed, opened a fresh pool
and held that connection for the life of the process; one still running at
exit was dropped mid-send.

A job blocked in synchronous code cannot be cancelled (cancellation lands at
its next ``await``); after the grace period it is counted as *abandoned* and
named in the log, and its daemon thread ends with the process.

``BACKGROUND_DRAIN_SECONDS`` (default 10) bounds the wait. The server's own
graceful-shutdown timeout (uvicorn's ``--timeout-graceful-shutdown``) must be
longer, or the process is killed before the drain ends.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import logging
import math
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Coroutine, List, Optional, Set

logger = logging.getLogger(__name__)

#: How long a drain waits for in-flight work when ``BACKGROUND_DRAIN_SECONDS``
#: is unset or unusable.
DRAIN_TIMEOUT_SECONDS = 10.0
#: How long cancelled work gets to unwind before it is counted abandoned.
CANCEL_GRACE_SECONDS = 1.0


@dataclass(eq=False)
class _Job:
    name: str
    loop: asyncio.AbstractEventLoop
    thread: threading.Thread
    result: "concurrent.futures.Future[Any]" = field(
        default_factory=concurrent.futures.Future
    )


@dataclass(eq=False)
class _Owner:
    jobs: Set[_Job] = field(default_factory=set)
    closed: bool = False
    refused: int = 0


@dataclass
class DrainResult:
    """What a drain found: work that finished in time, work it cancelled,
    work still running after the cancel (blocked in sync code), and work
    refused since the owner closed."""

    completed: int = 0
    cancelled: int = 0
    abandoned: int = 0
    refused: int = 0


_lock = threading.Lock()
_owners: "weakref.WeakKeyDictionary[Any, _Owner]" = weakref.WeakKeyDictionary()
_unowned = _Owner()


def _state(owner: Any) -> _Owner:
    if owner is None:
        return _unowned
    state = _owners.get(owner)
    if state is None:
        state = _owners[owner] = _Owner()
    return state


def drain_timeout() -> float:
    """``BACKGROUND_DRAIN_SECONDS``, or the default (with a warning) when it
    is not a finite number of seconds, zero or more."""
    from zephyrex.lib.Environment import env

    raw = (env("BACKGROUND_DRAIN_SECONDS") or "").strip()
    if not raw:
        return DRAIN_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = -1.0
    if not math.isfinite(seconds) or seconds < 0:
        logger.warning(
            "BACKGROUND_DRAIN_SECONDS=%r is not a number of seconds; using %s",
            raw,
            DRAIN_TIMEOUT_SECONDS,
        )
        return DRAIN_TIMEOUT_SECONDS
    return seconds


def _spawn(
    coro: Coroutine[Any, Any, Any],
    owner: Any,
    *,
    report_errors: bool,
    context: Optional[contextvars.Context] = None,
) -> Optional[_Job]:
    """Start ``coro`` on a tracked daemon thread with its own loop, in
    ``context`` (default: the thread's own, empty one); None, with ``coro``
    closed unrun, when ``owner`` is shut down."""
    name = getattr(coro, "__qualname__", None) or repr(coro)
    loop = asyncio.new_event_loop()

    def _run() -> None:
        try:
            with asyncio.Runner(loop_factory=lambda: loop) as runner:
                job.result.set_result(runner.run(coro, context=context))
        except asyncio.CancelledError as cancelled:
            job.result.set_exception(cancelled)
            logger.warning("Background coroutine %s was cancelled at shutdown", name)
        except Exception as error:  # noqa: BLE001 - reported below or to the caller
            job.result.set_exception(error)
            if report_errors:
                logger.exception("Background coroutine %s failed", name)
        finally:
            with _lock:
                state.jobs.discard(job)

    job = _Job(name, loop, threading.Thread(target=_run, name=f"background:{name}"))
    job.thread.daemon = True
    with _lock:
        state = _state(owner)
        accepted = not state.closed
        if accepted:
            state.jobs.add(job)
        else:
            state.refused += 1
    if not accepted:
        loop.close()
        coro.close()
        logger.warning("Not starting %s: its database is shutting down", name)
        return None
    job.thread.start()
    return job


def fire_and_forget(coro: Coroutine[Any, Any, Any], owner: Any = None) -> bool:
    """Run ``coro`` to completion on a thread of its own, without waiting.
    Whatever escapes it is logged. False, with ``coro`` closed unrun, when
    ``owner`` is shut down."""
    return _spawn(coro, owner, report_errors=True) is not None


def run_bounded(
    coro: Coroutine[Any, Any, Any],
    timeout: Optional[float],
    context: Optional[contextvars.Context] = None,
) -> Any:
    """Run ``coro`` on a thread of its own, in ``context`` if given, and wait
    up to ``timeout`` seconds (None: no bound) for its result, which is
    returned or raised. On a timeout (``TimeoutError``) the job keeps running
    as unowned work, which :func:`drain` waits for or counts."""
    job = _spawn(coro, None, report_errors=False, context=context)
    assert job is not None  # unowned work is never refused
    return job.result.result(timeout=timeout)


def _cancel(job: _Job) -> None:
    def _cancel_all() -> None:
        for task in asyncio.all_tasks(job.loop):
            task.cancel()

    try:
        job.loop.call_soon_threadsafe(_cancel_all)
    except RuntimeError:  # the loop closed: the job just finished
        pass


def _join_all(jobs: List[_Job], seconds: float) -> List[_Job]:
    """Wait up to ``seconds`` in all for ``jobs``; the ones still running."""
    deadline = time.monotonic() + max(seconds, 0.0)
    for job in jobs:
        job.thread.join(max(0.0, deadline - time.monotonic()))
    return [job for job in jobs if job.thread.is_alive()]


def drain(
    owner: Any = None,
    timeout: Optional[float] = None,
    *,
    close: bool = True,
) -> DrainResult:
    """Wait up to ``timeout`` seconds (default :func:`drain_timeout`) for
    ``owner``'s in-flight work, then cancel the rest. With ``close`` (the
    default) ``owner`` takes no new work until :func:`reopen`; unowned work
    is drained with ``close=False``, since one process holds many apps.
    Blocks: call it off the event loop."""
    with _lock:
        state = _state(owner)
        if close and owner is not None:
            state.closed = True
        jobs = list(state.jobs)
        refused = state.refused
    late = _join_all(jobs, drain_timeout() if timeout is None else timeout)
    for job in late:
        _cancel(job)
    stuck = _join_all(late, CANCEL_GRACE_SECONDS)
    result = DrainResult(
        completed=len(jobs) - len(late),
        cancelled=len(late) - len(stuck),
        abandoned=len(stuck),
        refused=refused,
    )
    if late or refused:
        logger.warning(
            "Background work at shutdown: %d finished, %d cancelled, "
            "%d still running (blocked: %s), %d refused",
            result.completed,
            result.cancelled,
            result.abandoned,
            ", ".join(job.name for job in stuck) or "none",
            result.refused,
        )
    return result


def reopen(owner: Any) -> None:
    """``owner`` takes background work again (a worker initialised anew)."""
    with _lock:
        state = _state(owner)
        state.closed = False
        state.refused = 0


def in_flight(owner: Any = None) -> int:
    """How much of ``owner``'s work is still running."""
    with _lock:
        return len(_state(owner).jobs)

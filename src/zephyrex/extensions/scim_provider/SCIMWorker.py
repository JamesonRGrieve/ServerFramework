# SPDX-License-Identifier: AGPL-3.0-or-later
"""The thread SCIM pushes and reconciles run on, with its own event loop.

A push reads and writes links and records between its HTTP calls, all
synchronously: on the app's loop each of those reads held every request
behind it. Here they hold only this worker's loop. Jobs for one target run
strictly in submission order (an ``asyncio.Lock`` per target on this one
loop is FIFO); jobs for different targets interleave at their HTTP awaits.

- The queue is bounded (``SCIM_WORKER_QUEUE``): a job past it is refused,
  logged and counted, never waited for, so the hook that enqueues it
  returns at once; its links stay flagged for the next push or reconcile.
- Each job runs under a fresh ``contextvars.Context`` (it never joins the
  request that enqueued it) inside its own ``session_scope()``: sessions it
  leaves in a transaction are closed when it ends.
- A failed job is logged with its target and counted. A loop that dies is
  started again by the next submission (counted in ``restarts``).
- ``stop(timeout)`` lets queued work finish within ``timeout``, cancels the
  rest, and never waits past it. A submission after it returns starts the
  worker again: one app's shutdown leaves it usable by the next.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from concurrent.futures import Future
from typing import Any, Awaitable, Callable, Dict, Optional

from zephyrex.database.RequestSessions import session_scope
from zephyrex.lib.Logging import logger

# Jobs waiting or running at once, across targets.
QUEUE_LIMIT = 256
# How long ``stop`` lets queued jobs finish before it cancels them.
STOP_TIMEOUT_SECONDS = 10.0

Job = Callable[[], Awaitable[Any]]


class QueueFull(RuntimeError):
    """The worker already holds ``QUEUE_LIMIT`` jobs."""


class SCIMWorker:
    """One thread, one event loop, jobs serialized per target."""

    def __init__(self, queue_limit: int = QUEUE_LIMIT) -> None:
        self.queue_limit = queue_limit
        self.queued = 0
        self.overflowed = 0
        self.failed = 0
        self.restarts = 0
        self._state = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._locks: Dict[str, asyncio.Lock] = {}
        self._stopping = False

    # ----- lifecycle ---------------------------------------------------------

    @property
    def running(self) -> bool:
        thread, loop = self._thread, self._loop
        return (
            thread is not None
            and thread.is_alive()
            and loop is not None
            and loop.is_running()
        )

    def start(self) -> None:
        """Start the thread and its loop (a no-op while they run)."""
        with self._state:
            self._stopping = False
            if self.running:
                return
            if self._thread is not None:
                self.restarts += 1
                logger.warning("The SCIM worker's loop had stopped; starting it again")
            ready = threading.Event()
            loop = asyncio.new_event_loop()
            self._loop = loop
            self._locks = {}
            self._thread = threading.Thread(
                target=self._serve, args=(loop, ready), name="scim-worker", daemon=True
            )
            self._thread.start()
        ready.wait(timeout=5)

    def _serve(self, loop: asyncio.AbstractEventLoop, ready: threading.Event) -> None:
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        try:
            loop.run_forever()
        except BaseException:  # noqa: BLE001 - logged; the next submission restarts
            logger.exception("The SCIM worker's loop died")
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
            finally:
                loop.close()

    def stop(self, timeout: float = STOP_TIMEOUT_SECONDS) -> None:
        """Let queued jobs finish within ``timeout``, cancel the rest, and
        end the thread. Returns within about ``timeout`` in every case.

        A submission while it stops does not start the loop again; one
        after it has returned does (the worker is shared by every app in
        the process, and one app's shutdown must not end the others')."""
        with self._state:
            self._stopping = True
            loop, thread = self._loop, self._thread
        try:
            self._stop(loop, thread, timeout)
        finally:
            with self._state:
                self._stopping = False

    def _stop(
        self,
        loop: Optional[asyncio.AbstractEventLoop],
        thread: Optional[threading.Thread],
        timeout: float,
    ) -> None:
        if loop is None or thread is None or not thread.is_alive():
            return
        deadline = time.monotonic() + timeout
        if loop.is_running():
            settled = asyncio.run_coroutine_threadsafe(self._settle(timeout), loop)
            try:
                settled.result(timeout=timeout + 1)
            except Exception:  # noqa: BLE001 - stopping goes on regardless
                logger.warning("The SCIM worker did not settle in time", exc_info=True)
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=max(0.0, deadline - time.monotonic()) + 1)
        if thread.is_alive():
            logger.warning("The SCIM worker's thread is still running past its stop")
            return
        with self._state:
            if self._thread is thread:  # a stopped worker starts afresh
                self._thread, self._loop = None, None

    async def _settle(self, timeout: float) -> None:
        current = asyncio.current_task()
        jobs = [task for task in asyncio.all_tasks() if task is not current]
        if not jobs:
            return
        _, unfinished = await asyncio.wait(jobs, timeout=timeout)
        for task in unfinished:
            task.cancel()
        if unfinished:
            logger.warning(
                "Stopping the SCIM worker cancelled %d unfinished job(s)",
                len(unfinished),
            )
            await asyncio.wait(unfinished, timeout=1)

    # ----- jobs --------------------------------------------------------------

    def submit(self, target: str, job: Job) -> "Future[Any]":
        """Queue ``job`` for ``target``: a future of its result. Raises
        :class:`QueueFull` (logged and counted) past the queue's limit."""
        with self._state:
            if self.queued >= self.queue_limit:
                self.overflowed += 1
                logger.warning(
                    "The SCIM worker's queue is full (%d): a job for %s was "
                    "dropped; its changes stay flagged",
                    self.queue_limit,
                    target,
                )
                raise QueueFull(target)
            self.queued += 1
        if not self.running and not self._stopping:
            self.start()
        loop = self._loop
        if loop is None or not loop.is_running():
            with self._state:
                self.queued -= 1
            raise RuntimeError("The SCIM worker is not running")
        # A fresh context: the job never joins the enqueuing request's
        # session scope or sees its request-scoped state.
        return contextvars.Context().run(
            asyncio.run_coroutine_threadsafe, self._run(target, job), loop
        )

    async def _run(self, target: str, job: Job) -> Any:
        try:
            lock = self._locks.get(target)
            if lock is None:
                lock = self._locks[target] = asyncio.Lock()
            async with lock:
                with session_scope():
                    return await job()
        except asyncio.CancelledError:
            raise
        except Exception:
            with self._state:
                self.failed += 1
            logger.exception("SCIM job for %s failed", target)
            raise
        finally:
            with self._state:
                self.queued -= 1

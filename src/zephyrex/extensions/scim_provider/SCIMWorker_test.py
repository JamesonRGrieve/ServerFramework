# SPDX-License-Identifier: AGPL-3.0-or-later
"""The SCIM worker: its own thread and loop, jobs in order per target, a
bounded queue, a stop that never hangs, failures and restarts counted."""

import asyncio
import contextvars
import threading
import time
from typing import Any, Iterator, List

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from zephyrex.database.RequestSessions import register_request_session
from zephyrex.extensions.scim_provider.SCIMWorker import QueueFull, SCIMWorker

# Only stops a hang: every wait below ends on an event, not on a clock, so a
# loaded runner slows these tests without failing them.
WAIT = 60.0


async def until(event: threading.Event) -> bool:
    """Wait on the worker's loop, without blocking it, for ``event``; False
    if it is not set within WAIT."""
    deadline = time.monotonic() + WAIT
    while not event.is_set():
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


@pytest.fixture
def worker() -> Iterator[SCIMWorker]:
    started = SCIMWorker()
    started.start()
    yield started
    started.stop(timeout=1)


def test_two_jobs_for_one_target_run_strictly_in_order(worker):
    events: List[str] = []

    def job(name: str, pause: float) -> Any:
        async def run() -> str:
            events.append(f"{name} start")
            await asyncio.sleep(pause)  # an HTTP call: the loop is free here
            events.append(f"{name} end")
            return name

        return run

    first = worker.submit("target-a", job("first", 0.2))
    second = worker.submit("target-a", job("second", 0.0))
    assert (first.result(WAIT), second.result(WAIT)) == ("first", "second")
    assert events == ["first start", "first end", "second start", "second end"]


def test_jobs_for_different_targets_interleave(worker):
    """The first target's job waits for the second's to finish: only if they
    interleave does it ever see that happen."""
    fast_done = threading.Event()

    async def slow() -> bool:
        return await until(fast_done)

    async def fast() -> None:
        fast_done.set()

    waited = worker.submit("target-a", lambda: slow())
    worker.submit("target-b", lambda: fast()).result(WAIT)
    assert waited.result(WAIT) is True, "target-b's job waited behind target-a's"


def test_a_slow_database_step_does_not_stall_the_app_loop(worker):
    """The job blocks its thread (a synchronous read between HTTP calls)
    until the app's loop has run another request: were the job on the app's
    loop, that could never happen and the job would give up."""
    app_ran = threading.Event()

    async def blocking() -> bool:
        return bool(app_ran.wait(WAIT))

    async def app() -> bool:
        pushed = asyncio.wrap_future(worker.submit("target-a", lambda: blocking()))
        await asyncio.sleep(0)  # another request's turn on the app's loop
        app_ran.set()
        return bool(await pushed)

    assert asyncio.run(app()) is True, "the job stalled the app's loop"


def test_stop_returns_within_its_timeout_with_work_queued():
    worker = SCIMWorker()
    worker.start()

    async def long() -> None:
        await asyncio.sleep(30)

    queued = [worker.submit(f"target-{n}", lambda: long()) for n in range(3)]
    started = time.monotonic()
    worker.stop(timeout=0.5)
    assert time.monotonic() - started < 3
    assert not worker.running
    for future in queued:
        assert future.done()
        assert future.cancelled() or future.exception(0) is not None


def test_a_full_queue_refuses_at_once_and_counts_it():
    worker = SCIMWorker(queue_limit=1)
    worker.start()
    try:

        release = threading.Event()

        async def waiting() -> None:
            await until(release)

        first = worker.submit("target-a", lambda: waiting())
        started = time.monotonic()
        with pytest.raises(QueueFull):
            worker.submit("target-a", lambda: waiting())
        # The first job holds its place until released: a submit that waited
        # for room would have waited all of WAIT, not refused at once.
        assert time.monotonic() - started < WAIT / 4
        assert worker.overflowed == 1
        release.set()
        first.result(WAIT)
        # Room again once the first job is done.
        worker.submit("target-a", lambda: waiting()).result(WAIT)
    finally:
        worker.stop(timeout=1)


def test_a_failed_job_is_counted_and_the_worker_goes_on(worker):
    async def fails() -> None:
        raise ValueError("the target refused")

    async def works() -> str:
        return "ok"

    with pytest.raises(ValueError, match="the target refused"):
        worker.submit("target-a", lambda: fails()).result(WAIT)
    assert worker.failed == 1
    assert worker.submit("target-a", lambda: works()).result(WAIT) == "ok"
    assert worker.queued == 0


def test_a_dead_loop_is_started_again_by_the_next_job(worker):
    async def works() -> str:
        return "ok"

    loop = worker._loop
    assert loop is not None
    loop.call_soon_threadsafe(loop.stop)  # the loop ends without a stop()
    assert worker._thread is not None
    worker._thread.join(WAIT)
    assert not worker.running

    assert worker.submit("target-a", lambda: works()).result(WAIT) == "ok"
    assert worker.restarts == 1


def test_a_job_does_not_see_the_submitter_s_context(worker):
    request_state: contextvars.ContextVar[str] = contextvars.ContextVar(
        "request_state", default="none"
    )
    request_state.set("the request's")

    async def reads() -> str:
        return request_state.get()

    assert worker.submit("target-a", lambda: reads()).result(WAIT) == "none"


def test_a_job_s_session_left_in_a_transaction_is_closed(worker):
    engine = create_engine("sqlite://")
    opened: List[Session] = []

    async def reads() -> None:
        session = Session(engine)
        register_request_session(session)  # as get_session() does
        session.execute(text("select 1"))  # begins a transaction
        opened.append(session)

    worker.submit("target-a", lambda: reads()).result(WAIT)
    assert not opened[0].in_transaction()


def test_a_stopped_worker_runs_the_next_job():
    """Regression: ``stop()`` left a latch set that only ``start()`` cleared,
    so the shared worker, once one app's shutdown stopped it, refused every
    later job ("The SCIM worker is not running")."""

    async def works() -> str:
        return "ok"

    worker = SCIMWorker()
    worker.start()
    try:
        worker.stop(timeout=1)
        assert not worker.running
        assert worker.submit("target-a", lambda: works()).result(WAIT) == "ok"
        assert worker.running
    finally:
        worker.stop(timeout=1)


def test_a_worker_stopped_before_it_started_runs_the_next_job():
    """The early return (no thread to stop) clears the latch too."""

    async def works() -> str:
        return "ok"

    worker = SCIMWorker()
    try:
        worker.stop(timeout=1)
        assert worker.submit("target-a", lambda: works()).result(WAIT) == "ok"
    finally:
        worker.stop(timeout=1)


def test_a_job_submitted_while_stopping_does_not_start_the_loop_again():
    async def works() -> str:
        return "ok"

    refused: List[BaseException] = []

    class SubmitsMidStop(SCIMWorker):
        def _stop(self, loop: Any, thread: Any, timeout: float) -> None:
            super()._stop(loop, thread, timeout)
            try:  # the loop has ended; the stop has not returned
                self.submit("target-a", lambda: works())
            except RuntimeError as exc:
                refused.append(exc)

    worker = SubmitsMidStop()
    worker.start()
    worker.stop(timeout=1)
    assert len(refused) == 1
    assert "not running" in str(refused[0])
    assert not worker.running
    assert worker.queued == 0
    assert worker.restarts == 0

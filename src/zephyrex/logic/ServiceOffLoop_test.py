# SPDX-License-Identifier: AGPL-3.0-or-later
"""A service's synchronous work runs on a worker thread, never on the event
loop the requests share: a plain ``def update``/``process``/handler, a
ScheduledService's state store, and the outbox drain's store."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, List, Optional

import pytest

from zephyrex.logic.AbstractService import (
    AbstractService,
    FairQueueConsumerService,
    InMemoryQueueSource,
    QueueConsumerService,
    ScheduledService,
)
from zephyrex.logic.Outbox import (
    InMemoryOutboxStore,
    OutboxEntry,
    make_outbox_drain_service,
)


async def _run_once(service: AbstractService, until: Any) -> None:
    """Run ``service``'s loop until ``until()`` holds (5 s at most)."""
    service.start()
    task = asyncio.create_task(service.run_service_loop())
    try:
        for _ in range(500):
            if until():
                return
            await asyncio.sleep(0.01)
    finally:
        service.stop()
        await asyncio.wait_for(task, 5)


# Every service here stops itself after a few passes and retries at once:
# a loop that never yields cannot be stopped from outside it, so no test
# may rely on that.
PASSES = 3


class _SyncUpdate(AbstractService):
    def __init__(self) -> None:
        super().__init__("system:test", interval_seconds=0, retry_delay_seconds=0)
        self.threads: List[int] = []

    def update(self) -> None:  # a plain def: synchronous work
        self.threads.append(threading.get_ident())
        if len(self.threads) >= PASSES:
            self.stop()


@pytest.mark.unit
async def test_a_plain_def_update_runs_off_the_event_loop() -> None:
    """The loop awaited update(): a plain def returned None, which raised,
    and counted as a failure every pass."""
    service = _SyncUpdate()
    await _run_once(service, lambda: service.threads)
    assert service.threads and threading.get_ident() not in service.threads
    assert service.failures == 0


class _AsyncUpdate(AbstractService):
    def __init__(self) -> None:
        super().__init__("system:test", interval_seconds=0, retry_delay_seconds=0)
        self.threads: List[int] = []

    async def update(self) -> None:
        self.threads.append(threading.get_ident())
        if len(self.threads) >= PASSES:
            self.stop()


@pytest.mark.unit
async def test_an_async_update_still_runs_on_the_event_loop() -> None:
    service = _AsyncUpdate()
    await _run_once(service, lambda: service.threads)
    assert service.threads and set(service.threads) == {threading.get_ident()}


class _Busy(AbstractService):
    """An update with nothing to await, run back to back."""

    def __init__(self) -> None:
        super().__init__("system:test", interval_seconds=0, retry_delay_seconds=0)
        self.calls = 0

    async def update(self) -> None:
        self.calls += 1
        if self.calls >= 200:
            self.stop()


@pytest.mark.unit
async def test_a_service_with_no_interval_lets_the_loop_serve_other_work() -> None:
    """run_service_loop never yielded between passes: an update with nothing
    to await under interval_seconds=0 held the event loop (and every request
    on the worker) until the service stopped. It stops itself here, so the
    old loop ends too, with the other task starved until then."""
    service = _Busy()
    service.start()
    other_ran_after: List[int] = []

    async def other_request() -> None:
        other_ran_after.append(service.calls)

    # The service's task is scheduled first, so the other task gets the
    # loop only when the service yields it.
    loop_task = asyncio.create_task(service.run_service_loop())
    other = asyncio.create_task(other_request())
    await asyncio.wait_for(loop_task, 5)
    await other
    assert other_ran_after and other_ran_after[0] < 200


class _SyncScheduled(ScheduledService):
    def update(self) -> None:
        self.passes = getattr(self, "passes", 0) + 1
        if self.passes >= PASSES:
            self.stop()


@pytest.mark.unit
async def test_a_scheduled_service_saves_its_state_off_the_event_loop() -> None:
    saved_on: List[int] = []

    def state_store(service_id: str, value: Optional[Any] = None) -> None:
        if value is not None:
            saved_on.append(threading.get_ident())

    service = _SyncScheduled(
        "system:test",
        interval_seconds=0,
        retry_delay_seconds=0,
        state_store=state_store,
    )
    await _run_once(service, lambda: saved_on)
    assert saved_on and threading.get_ident() not in saved_on


class _SyncConsumer(QueueConsumerService):
    def __init__(self, source: InMemoryQueueSource) -> None:
        super().__init__("system:test", queue_source=source)
        self.threads: List[int] = []

    def process(self, item: dict) -> None:
        self.threads.append(threading.get_ident())


@pytest.mark.unit
async def test_a_plain_def_process_runs_off_the_event_loop_and_is_acked() -> None:
    source = InMemoryQueueSource()
    source.push({"id": "job-1"})
    consumer = _SyncConsumer(source)
    await consumer.update()
    assert consumer.threads and threading.get_ident() not in consumer.threads
    assert source.acked == [{"id": "job-1"}]


@pytest.mark.unit
async def test_a_fair_consumer_s_plain_handler_runs_off_the_event_loop() -> None:
    source = InMemoryQueueSource()
    source.push({"id": "job-2"})
    threads: List[int] = []
    consumer = FairQueueConsumerService(
        "system:test",
        queue_source=source,
        handler=lambda item: threads.append(threading.get_ident()),
    )
    await consumer.update()
    assert threads and threading.get_ident() not in threads
    assert source.acked == [{"id": "job-2"}]


class _RecordingStore(InMemoryOutboxStore):
    """The outbox store contract is synchronous (a database store blocks)."""

    def __init__(self) -> None:
        super().__init__()
        self.threads: List[int] = []

    def claim_pending(self, limit: int = 10) -> List[OutboxEntry]:
        self.threads.append(threading.get_ident())
        return super().claim_pending(limit)

    def mark_complete(self, id: str) -> None:
        self.threads.append(threading.get_ident())
        super().mark_complete(id)


@pytest.mark.unit
async def test_the_outbox_drain_calls_its_store_off_the_event_loop() -> None:
    store = _RecordingStore()
    store.enqueue(
        OutboxEntry(
            operation_type="user.create",
            target_provider="stripe",
            target_ability="customers.create",
            payload={},
            idempotency_key="off-loop-1",
        )
    )

    async def executor(item: dict) -> None:
        return None

    drain = make_outbox_drain_service(store, executor=executor)
    await drain.update()
    entry = store.find_by_idempotency_key("off-loop-1")
    assert entry is not None and entry.status == "complete"
    assert store.threads and threading.get_ident() not in store.threads

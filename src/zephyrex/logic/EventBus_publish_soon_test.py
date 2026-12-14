# SPDX-License-Identifier: AGPL-3.0-or-later
"""AbstractEventBus.publish_soon: a publish from synchronous code runs on
the bus's own loop, never on a short-lived one.

rpg-ai dev (2026-12-14): rooms published each change through
``_cache_sync_run``, which drives the coroutine on a loop of its own. The
broker's connections belong to the app's loop, so the publishes failed with
"Event loop is closed" (91 in 33 minutes), left wiring tasks pending, and
clients fell back to polling."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, List, Optional

import pytest
from pydantic import BaseModel

from zephyrex.logic.EventBus import (
    InMemoryBrokerTransport,
    InMemoryEventBus,
    RedisStreamsEventBus,
)


class RoomChanged(BaseModel):
    room_id: str


class LoopBoundTransport(InMemoryBrokerTransport):
    """A transport whose connections belong to the first loop that used it,
    as a real broker client's do: any other loop is refused."""

    def __init__(self) -> None:
        super().__init__()
        self.owner: Optional[asyncio.AbstractEventLoop] = None
        self.sent: List[bytes] = []

    def _check(self) -> None:
        loop = asyncio.get_running_loop()
        if self.owner is None:
            self.owner = loop
        elif loop is not self.owner:
            raise RuntimeError("Event loop is closed")

    async def send(self, topic: str, payload: bytes) -> None:
        self._check()
        self.sent.append(payload)
        await super().send(topic, payload)

    async def subscribe(self, topic: str, handler: Any) -> None:
        self._check()
        await super().subscribe(topic, handler)


class HomeLoop:
    """An event loop running on a thread of its own, as the app's is."""

    def __enter__(self) -> asyncio.AbstractEventLoop:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        return self.loop

    def __exit__(self, *exc: Any) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


def _on(loop: asyncio.AbstractEventLoop, coro: Any) -> Any:
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=5)


def _settle(loop: asyncio.AbstractEventLoop) -> None:
    async def tick() -> None:
        for _ in range(5):
            await asyncio.sleep(0)

    _on(loop, tick())


def _room(event: BaseModel) -> str:
    """subscribe hands handlers a BaseModel; these tests only send RoomChanged."""
    assert isinstance(event, RoomChanged)
    return event.room_id


def test_a_publish_from_a_worker_thread_runs_on_the_home_loop() -> None:
    transport = LoopBoundTransport()
    bus = RedisStreamsEventBus(transport=transport)
    received: List[str] = []
    with HomeLoop() as home:

        async def start() -> None:
            bus.subscribe(RoomChanged, lambda e: received.append(_room(e)))
            await bus.publish(RoomChanged(room_id="warmup"))

        _on(home, start())
        # A sync route on the threadpool: no loop on this thread.
        worker = threading.Thread(
            target=bus.publish_soon, args=(RoomChanged(room_id="r1"),)
        )
        worker.start()
        worker.join()
        _settle(home)
    assert received == ["warmup", "r1"]
    assert len(transport.sent) == 2


def test_the_old_bridge_published_on_a_loop_the_transport_refuses() -> None:
    """What publish_soon replaces: the coroutine driven on its own loop."""
    transport = LoopBoundTransport()
    bus = RedisStreamsEventBus(transport=transport)
    with HomeLoop() as home:
        _on(home, bus.publish(RoomChanged(room_id="warmup")))
        with pytest.raises(RuntimeError, match="Event loop is closed"):
            asyncio.run(bus.publish(RoomChanged(room_id="r1")))


def test_a_publish_on_the_loop_thread_does_not_wait() -> None:
    """A manager hook run on the loop: the publish is a task, and the hook
    returns before it runs."""
    bus = InMemoryEventBus()
    received: List[str] = []
    bus.subscribe(RoomChanged, lambda e: received.append(_room(e)))

    async def hook() -> List[str]:
        bus.publish_soon(RoomChanged(room_id="r1"))
        before = list(received)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return before

    assert asyncio.run(hook()) == []
    assert received == ["r1"]


def test_with_no_loop_anywhere_it_publishes_at_once() -> None:
    """A script or the CLI: no loop to hand the publish to."""
    bus = InMemoryEventBus()
    received: List[str] = []
    bus.subscribe(RoomChanged, lambda e: received.append(_room(e)))
    bus.publish_soon(RoomChanged(room_id="r1"))
    assert received == ["r1"]


def test_a_failed_publish_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    bus = InMemoryEventBus()
    bus.close_now()

    async def hook() -> None:
        bus.publish_soon(RoomChanged(room_id="r1"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    with caplog.at_level("ERROR", logger="zephyrex.logic.EventBus"):
        asyncio.run(hook())
    assert "a publish from synchronous code failed" in caplog.text
    assert "Event bus is closed" in caplog.text


def test_a_bus_homed_at_startup_takes_a_first_publish_from_a_thread() -> None:
    """rpg-ai dev (2026-12-14): every route ran off the loop, so nothing on
    the loop ever published or subscribed and the bus never learned its home.
    The lifespan records it; the first publish ever, from a worker thread,
    then runs on the loop the transport belongs to."""
    transport = LoopBoundTransport()
    bus = RedisStreamsEventBus(transport=transport)
    received: List[str] = []
    # A follower subscribed at import: no loop, so the topic waits unwired.
    bus.subscribe(RoomChanged, lambda e: received.append(_room(e)))
    with HomeLoop() as home:

        async def lifespan() -> None:
            bus.note_home_loop()

        _on(home, lifespan())
        assert transport.owner is None  # startup itself sent nothing
        worker = threading.Thread(
            target=bus.publish_soon, args=(RoomChanged(room_id="r1"),)
        )
        worker.start()
        worker.join()
        _settle(home)
        assert transport.owner is home
    assert received == ["r1"]


def test_the_last_resort_loop_is_never_taken_for_home() -> None:
    """With no home yet, publish_soon runs the publish on a loop of its own,
    which closes after it. Recording that loop would send every later
    publish down the same path; the bus is still homed when the app's loop
    is recorded, and a thread's publish then runs there."""
    bus = InMemoryEventBus()
    received: List[str] = []
    bus.subscribe(RoomChanged, lambda e: received.append(_room(e)))
    first = threading.Thread(
        target=bus.publish_soon, args=(RoomChanged(room_id="r1"),)
    )
    first.start()
    first.join()
    assert received == ["r1"]
    assert bus._home_loop is None
    with HomeLoop() as home:

        async def lifespan() -> None:
            bus.note_home_loop()

        _on(home, lifespan())
        assert bus._home_loop is home
        ran_on: List[Optional[asyncio.AbstractEventLoop]] = []

        async def where(event: BaseModel) -> None:
            ran_on.append(asyncio.get_running_loop())

        bus.subscribe(RoomChanged, where)
        second = threading.Thread(
            target=bus.publish_soon, args=(RoomChanged(room_id="r2"),)
        )
        second.start()
        second.join()
        _settle(home)
        assert ran_on == [home]
    assert received == ["r1", "r2"]

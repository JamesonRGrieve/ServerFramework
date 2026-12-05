# SPDX-License-Identifier: AGPL-3.0-or-later
"""A subscriber can leave a bus: unsubscribe (idempotent), a subscription
block, and follow(), which set_event_bus moves off a swapped-out bus so the
old bus delivers nothing and can be collected."""

from __future__ import annotations

import asyncio
import gc
import weakref

import pytest
from pydantic import BaseModel

from zephyrex.logic.EventBus import (
    InMemoryBrokerTransport,
    InMemoryEventBus,
    RedisStreamsEventBus,
    follow,
    get_event_bus,
    set_event_bus,
)


class Ping(BaseModel):
    n: int


class Pong(BaseModel):
    n: int


class _Feed:
    """Stands in for a process-wide subscriber such as conversations' FEED."""

    def __init__(self) -> None:
        self.got: list[int] = []

    def deliver(self, event: Ping) -> None:
        self.got.append(event.n)


@pytest.mark.asyncio
async def test_an_unsubscribed_handler_gets_nothing_and_a_second_call_is_a_no_op():
    bus, feed, other = InMemoryEventBus(), _Feed(), _Feed()
    bus.subscribe(Ping, feed.deliver)
    bus.subscribe(Ping, other.deliver)
    assert bus.unsubscribe(Ping, feed.deliver) is True  # a fresh bound method
    assert bus.unsubscribe(Ping, feed.deliver) is False
    assert bus.unsubscribe(Pong, feed.deliver) is False
    await bus.publish(Ping(n=1))
    assert (feed.got, other.got) == ([], [1])


@pytest.mark.asyncio
async def test_unsubscribe_removes_every_registration_of_the_handler():
    bus, feed = InMemoryEventBus(), _Feed()
    bus.subscribe(Ping, feed.deliver)
    bus.subscribe(Ping, feed.deliver)
    assert bus.unsubscribe(Ping, feed.deliver) is True
    await bus.publish(Ping(n=1))
    assert feed.got == []


@pytest.mark.asyncio
async def test_a_subscription_block_unsubscribes_on_exit_even_on_error():
    bus, feed = InMemoryEventBus(), _Feed()
    with pytest.raises(RuntimeError):
        with bus.subscription(Ping, feed.deliver):
            await bus.publish(Ping(n=1))
            raise RuntimeError("boom")
    await bus.publish(Ping(n=2))
    assert feed.got == [1]


@pytest.mark.asyncio
async def test_a_broker_bus_unsubscribe_stops_delivery():
    bus, feed, other = (
        RedisStreamsEventBus(transport=InMemoryBrokerTransport()),
        _Feed(),
        _Feed(),
    )
    bus.subscribe(Ping, feed.deliver)
    bus.subscribe(Ping, other.deliver)
    await asyncio.sleep(0)  # the topic wires up on the loop
    await bus.publish(Ping(n=1))
    assert bus.unsubscribe(Ping, feed.deliver) is True
    assert bus.unsubscribe(Ping, feed.deliver) is False
    await bus.publish(Ping(n=2))
    assert (feed.got, other.got) == ([1], [1, 2])
    await bus.close()


@pytest.mark.asyncio
async def test_after_a_swap_the_old_bus_delivers_nothing_and_can_be_collected():
    previous = get_event_bus()
    old = InMemoryEventBus()
    set_event_bus(old)
    feed = _Feed()
    following = follow(Ping, feed.deliver)
    try:
        await old.publish(Ping(n=1))
        new = InMemoryEventBus()
        set_event_bus(new)

        await old.publish(Ping(n=2))  # the follower has left it
        await new.publish(Ping(n=3))
        assert feed.got == [1, 3]

        gone = weakref.ref(old)
        del old
        gc.collect()
        assert gone() is None, "something still holds the swapped-out bus"
    finally:
        following.stop()
        set_event_bus(previous)


@pytest.mark.asyncio
async def test_a_stopped_follower_leaves_the_bus_and_does_not_follow_a_swap():
    previous = get_event_bus()
    first, second, feed = InMemoryEventBus(), InMemoryEventBus(), _Feed()
    set_event_bus(first)
    try:
        with follow(Ping, feed.deliver):
            await first.publish(Ping(n=1))
        set_event_bus(second)
        await first.publish(Ping(n=2))
        await second.publish(Ping(n=3))
        assert feed.got == [1]
    finally:
        set_event_bus(previous)


# ---- a block or a follower owns one registration (SF Schema's review) ----


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", "broker"])
async def test_leaving_a_block_keeps_the_handlers_other_registration(kind):
    bus = (
        InMemoryEventBus()
        if kind == "memory"
        else RedisStreamsEventBus(transport=InMemoryBrokerTransport())
    )
    feed = _Feed()
    bus.subscribe(Ping, feed.deliver)
    with bus.subscription(Ping, feed.deliver):
        pass
    await bus.publish(Ping(n=1))
    assert feed.got == [1]
    await bus.close()


@pytest.mark.asyncio
async def test_stopping_one_follower_leaves_another_of_the_same_handler():
    previous = set_event_bus(InMemoryEventBus())
    feed = _Feed()
    first, second = follow(Ping, feed.deliver), follow(Ping, feed.deliver)
    try:
        first.stop()
        await get_event_bus().publish(Ping(n=1))
        assert feed.got == [1]
    finally:
        second.stop()
        set_event_bus(previous)


def test_set_event_bus_returns_the_bus_it_replaced():
    replacement = InMemoryEventBus()
    previous = set_event_bus(replacement)
    try:
        assert set_event_bus(replacement) is replacement  # no change
    finally:
        assert set_event_bus(previous) is replacement


# ---- a broker topic subscribed with no loop running is not left deaf ----


def test_a_swap_with_no_running_loop_still_wires_the_followed_topic():
    previous = set_event_bus(InMemoryEventBus())
    feed = _Feed()
    following = follow(Ping, feed.deliver)
    broker = RedisStreamsEventBus(transport=InMemoryBrokerTransport())
    try:
        set_event_bus(broker)  # no loop: the topic cannot wire yet

        async def publish() -> None:
            await broker.publish(Ping(n=1))
            await broker.publish(Ping(n=2))

        asyncio.run(publish())
        assert feed.got == [1, 2]
    finally:
        following.stop()
        set_event_bus(previous)
        asyncio.run(broker.close())


# ---- threads ----


def test_concurrent_subscribe_and_unsubscribe_lose_no_registration():
    import threading

    bus = InMemoryEventBus()
    kept = [_Feed() for _ in range(8)]
    churn = _Feed()
    start = threading.Barrier(len(kept) + 1)

    def keep(feed: _Feed) -> None:
        start.wait()
        for _ in range(200):
            bus.subscribe(Ping, feed.deliver)

    def churning() -> None:
        start.wait()
        for _ in range(1600):
            bus.subscribe(Ping, churn.deliver)
            bus.unsubscribe(Ping, churn.deliver)

    threads = [threading.Thread(target=keep, args=(f,)) for f in kept]
    threads.append(threading.Thread(target=churning))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    asyncio.run(bus.publish(Ping(n=1)))
    assert [len(f.got) for f in kept] == [200] * len(kept)
    assert churn.got == []


# ---- the process-wide hubs follow a swap ----


def _room_hub():
    from zephyrex.extensions.rooms.BLL_Rooms import RoomChange, RoomHub

    return RoomHub(), RoomChange, lambda hub: hub.join(("t", "r"))


def _world_hub():
    from zephyrex.extensions.external_vtt.BLL_External_VTT import VTTEvent, WorldHub

    return WorldHub(), VTTEvent, lambda hub: hub.join("w")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hub_for", [_room_hub, _world_hub], ids=["rooms", "external_vtt"]
)
async def test_a_hub_leaves_a_swapped_out_bus_and_hears_the_new_one(hub_for):
    hub, event_class, join = hub_for()
    got: list = []
    hub.deliver = got.append  # what follow() subscribes on the first join
    previous = set_event_bus(InMemoryEventBus())
    try:
        join(hub)
        old = get_event_bus()
        new = InMemoryEventBus()
        set_event_bus(new)
        join(hub)  # a later join does not subscribe again

        await old.publish(event_class.model_construct())
        assert got == []
        event = event_class.model_construct()
        await new.publish(event)
        assert got == [event]

        gone = weakref.ref(old)
        del old
        gc.collect()
        assert gone() is None, "the hub still holds the swapped-out bus"
    finally:
        hub._following.stop()
        set_event_bus(previous)

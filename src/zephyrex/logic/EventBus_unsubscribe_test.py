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

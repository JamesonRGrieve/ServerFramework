# SPDX-License-Identifier: AGPL-3.0-or-later
"""At shutdown the app closes the event bus its startup installed (Valkey's),
puts an open in-memory bus in its place, and leaves alone a bus it did not
install."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from zephyrex.app import _close_started_event_bus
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


@pytest.mark.asyncio
async def test_shutdown_closes_the_bus_startup_installed():
    before_startup = InMemoryEventBus()
    previous = set_event_bus(before_startup)
    got: list = []
    following = follow(Ping, got.append)
    transport = InMemoryBrokerTransport()
    started = RedisStreamsEventBus(transport=transport)
    try:
        set_event_bus(started)  # what the Valkey wiring does
        await _close_started_event_bus(before_startup)

        assert transport._closed
        active = get_event_bus()
        assert isinstance(active, InMemoryEventBus)
        assert active is not before_startup
        assert following.bus is active
        await active.publish(Ping(n=1))
        assert got == [Ping(n=1)]
    finally:
        following.stop()
        set_event_bus(previous)


@pytest.mark.asyncio
async def test_shutdown_leaves_a_bus_it_did_not_install_open():
    bus = InMemoryEventBus()
    previous = set_event_bus(bus)
    try:
        await _close_started_event_bus(bus)
        assert get_event_bus() is bus
        await bus.publish(Ping(n=1))  # still open
    finally:
        set_event_bus(previous)

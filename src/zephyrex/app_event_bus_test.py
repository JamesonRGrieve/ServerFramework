# SPDX-License-Identifier: AGPL-3.0-or-later
"""At shutdown an app closes the event bus its startup installed (Valkey's),
puts an open in-memory bus in its place if that bus is still active, and
leaves alone a bus it did not install, even with another app in the process."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from zephyrex.app import _bus_installed_by_startup, _close_started_event_bus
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


def _start(bus_to_install=None):
    """A fake startup: what the lifespan records around the Valkey wiring."""
    before = get_event_bus()
    if bus_to_install is not None:
        set_event_bus(bus_to_install)
    return _bus_installed_by_startup(before)


def _streams_bus() -> tuple[RedisStreamsEventBus, InMemoryBrokerTransport]:
    transport = InMemoryBrokerTransport()
    return RedisStreamsEventBus(transport=transport), transport


@pytest.mark.asyncio
async def test_shutdown_closes_the_bus_startup_installed():
    previous = set_event_bus(InMemoryEventBus())
    got: list = []
    following = follow(Ping, got.append)
    started, transport = _streams_bus()
    try:
        installed = _start(started)
        assert installed is started
        await _close_started_event_bus(installed)

        assert transport._closed
        active = get_event_bus()
        assert isinstance(active, InMemoryEventBus)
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
        installed = _start()  # no swap
        assert installed is None
        await _close_started_event_bus(installed)
        assert get_event_bus() is bus
        await bus.publish(Ping(n=1))  # still open
    finally:
        set_event_bus(previous)


@pytest.mark.asyncio
async def test_with_two_apps_each_closes_its_own_bus_only():
    """A installs Va; B installs Vb over it. A's shutdown closes Va and leaves
    Vb active and open for B; B's shutdown then closes Vb."""
    previous = set_event_bus(InMemoryEventBus())
    va, va_transport = _streams_bus()
    vb, vb_transport = _streams_bus()
    try:
        installed_a = _start(va)
        installed_b = _start(vb)

        await _close_started_event_bus(installed_a)
        assert va_transport._closed
        assert get_event_bus() is vb and not vb_transport._closed

        await _close_started_event_bus(installed_b)
        assert vb_transport._closed
        assert isinstance(get_event_bus(), InMemoryEventBus)
    finally:
        set_event_bus(previous)


@pytest.mark.asyncio
async def test_an_app_that_did_not_swap_leaves_the_other_apps_bus_alone():
    """A installs Va; B starts without swapping. B's shutdown closes nothing."""
    previous = set_event_bus(InMemoryEventBus())
    va, va_transport = _streams_bus()
    try:
        installed_a = _start(va)
        installed_b = _start()
        await _close_started_event_bus(installed_b)
        assert get_event_bus() is va and not va_transport._closed
        await _close_started_event_bus(installed_a)
        assert va_transport._closed
    finally:
        set_event_bus(previous)


@pytest.mark.asyncio
async def test_startup_homes_the_bus_it_ends_with_on_its_loop():
    """After the Valkey swap the lifespan records its loop as the active
    bus's home, so publishes from threads reach the transport's loop."""
    import asyncio

    from zephyrex.app import _home_event_bus_here

    previous = set_event_bus(InMemoryEventBus())
    started, _transport = _streams_bus()
    try:
        installed = _start(started)
        assert started._home_loop is None
        _home_event_bus_here()
        assert started._home_loop is asyncio.get_running_loop()
        await _close_started_event_bus(installed)
    finally:
        set_event_bus(previous)

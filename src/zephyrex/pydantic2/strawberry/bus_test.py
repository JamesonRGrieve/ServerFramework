# SPDX-License-Identifier: AGPL-3.0-or-later
"""The GraphQL subscription bus: Valkey when configured, else in-process.

The Valkey cases run against a real server (``ZEPHYREX_TEST_VALKEY_SERVER``,
as ValkeyBroadcast_test does); each "worker" is its own bus, as two server
processes would have.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, List

import pytest

from zephyrex.extensions.database_memory.PRV_Valkey import PRV_Valkey
from zephyrex.extensions.database_memory.ValkeyBroadcast_test import (  # noqa: F401
    VALKEY_SERVER,
    _free_port,
    valkey_url,
)
from zephyrex.pydantic2.strawberry import bus as bus_module
from zephyrex.pydantic2.strawberry.bus import (
    SubscriptionBus,
    configured_valkey_url,
    redacted,
    start_subscription_bus,
    stop_subscription_bus,
    subscription_bus,
)

needs_valkey = pytest.mark.skipif(
    not VALKEY_SERVER, reason="ZEPHYREX_TEST_VALKEY_SERVER names no valkey-server"
)
URL_NAMES = ("DATABASE_MEMORY_URL", "VALKEY_URI", "VALKEY_URL")


@pytest.fixture
def no_valkey_configured(monkeypatch):
    for name in URL_NAMES:
        monkeypatch.setenv(name, "")


async def _next(messages, timeout: float = 5.0) -> str:
    return await asyncio.wait_for(messages.__anext__(), timeout=timeout)


async def _nothing_more(messages, wait: float = 0.5) -> bool:
    try:
        await asyncio.wait_for(messages.__anext__(), timeout=wait)
    except asyncio.TimeoutError:
        return True
    return False


# --- configuration -----------------------------------------------------------


def test_the_url_follows_the_database_memory_resolution(monkeypatch):
    for name in URL_NAMES:
        monkeypatch.setenv(name, "")
    assert configured_valkey_url() is None
    monkeypatch.setenv("VALKEY_URL", "redis://c:6379/0")
    assert configured_valkey_url() == "redis://c:6379/0"
    monkeypatch.setenv("VALKEY_URI", "redis://b:6379/0")
    assert configured_valkey_url() == "redis://b:6379/0"
    monkeypatch.setenv("DATABASE_MEMORY_URL", "redis://a:6379/0")
    assert configured_valkey_url() == "redis://a:6379/0"


def test_a_logged_url_carries_no_credentials():
    assert redacted("redis://user:s3cret@cache:6380/2") == "redis://cache:6380/2"


# --- in-process --------------------------------------------------------------


def test_the_in_process_bus_delivers_within_the_worker():
    async def main():
        bus = SubscriptionBus()
        await bus.connect()
        async with bus.subscribe("a") as a, bus.subscribe("b") as b:
            await bus.publish("a", "one")
            assert await _next(a) == "one"
            assert await _nothing_more(b)
        assert not bus.subscribed("a")
        await bus.close()

    asyncio.run(main())


def test_closing_the_bus_ends_its_subscriptions():
    async def main():
        bus = SubscriptionBus()
        async with bus.subscribe("a") as messages:
            await bus.close()
            assert [message async for message in messages] == []
        await bus.publish("a", "late")  # ignored, not raised

    asyncio.run(main())


def test_a_subscriber_that_falls_behind_loses_events_not_the_bus(monkeypatch):
    monkeypatch.setattr(bus_module, "QUEUE_LIMIT", 2)

    async def main():
        bus = SubscriptionBus()
        async with bus.subscribe("a") as slow, bus.subscribe("a") as fast:
            for n in range(3):
                await bus.publish("a", str(n))
                assert await _next(fast) == str(n)
            assert [await _next(slow), await _next(slow)] == ["0", "1"]
            assert await _nothing_more(slow)
        await bus.close()

    asyncio.run(main())


def test_without_a_url_the_worker_uses_the_in_process_bus(no_valkey_configured):
    async def main():
        bus = await start_subscription_bus()
        try:
            assert subscription_bus() is bus and not bus.shared
        finally:
            await stop_subscription_bus()
        assert subscription_bus() is not bus

    asyncio.run(main())


class _Recorder:
    def __init__(self) -> None:
        self.errors: List[str] = []

    def error(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.errors.append(message)

    def warning(self, *args: Any, **kwargs: Any) -> None:
        pass

    info = debug = warning


def test_an_unreachable_valkey_falls_back_without_failing(monkeypatch):
    dead = f"redis://user:s3cret@127.0.0.1:{_free_port()}/0"
    monkeypatch.setenv("DATABASE_MEMORY_URL", dead)
    recorder = _Recorder()
    monkeypatch.setattr(bus_module, "logger", recorder)
    logged = recorder.errors

    async def main():
        bus = await start_subscription_bus()
        try:
            assert not bus.shared
            async with bus.subscribe("a") as messages:
                await bus.publish("a", "still works here")
                assert await _next(messages) == "still works here"
        finally:
            await stop_subscription_bus()

    asyncio.run(main())
    assert len(logged) == 1 and "falling back" in logged[0]
    assert "s3cret" not in logged[0]
    assert dead not in PRV_Valkey._connections


# --- Valkey ------------------------------------------------------------------


async def _client_count(url: str) -> int:
    from redis import asyncio as redis_asyncio

    probe = redis_asyncio.from_url(url)
    try:
        return len(await probe.client_list())
    finally:
        await probe.aclose()


async def _worker(url: str) -> SubscriptionBus:
    """One worker's bus over ``url``, as the lifespan builds it."""
    built = await bus_module._valkey_bus(url)
    assert built is not None and built.shared
    await built.connect()
    return built


@needs_valkey
def test_an_event_from_one_worker_reaches_a_subscriber_on_another(valkey_url):
    async def main():
        # Over Valkey a publish reaches subscribers only through the server's
        # pub/sub (never locally), so two buses here are two workers.
        first = await _worker(valkey_url)
        second = await _worker(valkey_url)
        try:
            async with (
                second.subscribe("teammanager_created") as there,
                first.subscribe("teammanager_created") as here,
            ):
                message = json.dumps({"action": "created", "id": "t1"})
                await first.publish("teammanager_created", message)
                assert await _next(there) == message
                # The publisher's own subscribers hear it once, not twice.
                assert await _next(here) == message
                assert await _nothing_more(here)
        finally:
            await first.close()
            await second.close()

    asyncio.run(main())


@needs_valkey
def test_the_lifespan_bus_uses_valkey_and_leaves_no_connection(valkey_url, monkeypatch):
    for name in URL_NAMES:
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("VALKEY_URL", valkey_url)

    async def main():
        idle = await _client_count(valkey_url)
        bus = await start_subscription_bus()
        assert bus.shared
        async with bus.subscribe("x_created") as messages:
            await bus.publish("x_created", "m")
            assert await _next(messages) == "m"
        assert await _client_count(valkey_url) > idle
        await stop_subscription_bus()
        for _ in range(50):
            if await _client_count(valkey_url) == idle:
                break
            await asyncio.sleep(0.1)
        assert await _client_count(valkey_url) == idle
        assert valkey_url not in PRV_Valkey._connections

    asyncio.run(main())


@needs_valkey
def test_events_over_valkey_stay_id_only(valkey_url):
    from zephyrex.pydantic2.strawberry.Pydantic2Strawberry_subscription_test import (
        ROWS,
        _graphql,
    )

    async def main():
        worker = await _worker(valkey_url)
        previous = bus_module._bus
        bus_module._bus = worker
        try:
            async with worker.subscribe("x_created") as messages:
                await _graphql()._publish_mutation_event(
                    "x", "created", "create", result=ROWS["seen"]
                )
                return json.loads(await _next(messages))
        finally:
            bus_module._bus = previous
            await worker.close()

    assert asyncio.run(main()) == {"action": "created", "id": "seen"}

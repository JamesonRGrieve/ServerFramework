# SPDX-License-Identifier: AGPL-3.0-or-later
"""The Valkey backends keep the async client on its own loop, cache only the
tables configured for it, and can be switched off."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from types import SimpleNamespace
from typing import Any, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import zephyrex.extensions.database_memory.ValkeyHomeLoop as home_module
import zephyrex.logic.AbstractLogicManager.manager as manager_module
from zephyrex.extensions.database_memory.ValkeyEntityCache import ValkeyEntityCache
from zephyrex.extensions.database_memory.ValkeyHomeLoop import on_home_loop
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager, _cache_sync_run


class _Pool:
    connection_class = object

    def __init__(self, connection_class: Any = None, **kwargs: Any) -> None:
        self.connection_kwargs = dict(kwargs)
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class _Client:
    """Records the loop each call ran on, like a loop-bound redis client.

    Closes its pool as redis-py 8 does: a client given a pool never closes it
    unless ``aclose(close_connection_pool=True)`` says so."""

    made: list["_Client"] = []

    def __init__(self, connection_pool: Optional[_Pool] = None) -> None:
        self.auto_close_connection_pool = connection_pool is None
        self.connection_pool = connection_pool or _Pool(host="valkey")
        self.loops: list[asyncio.AbstractEventLoop] = []
        _Client.made.append(self)

    @property
    def closed(self) -> bool:
        """Whether its pool's connections are closed, not just released."""
        return self.connection_pool.closed

    async def get(self, key: str) -> str:
        self.loops.append(asyncio.get_running_loop())
        return key

    async def aclose(self, close_connection_pool: Optional[bool] = None) -> None:
        if close_connection_pool or (
            close_connection_pool is None and self.auto_close_connection_pool
        ):
            await self.connection_pool.aclose()


class _Backend:
    def __init__(self, client: _Client) -> None:
        self._client = client

    @on_home_loop
    async def read(self, key: str) -> str:
        return await self._client.get(key)


@pytest.fixture
def home_loop() -> Iterator[asyncio.AbstractEventLoop]:
    """A running loop on its own thread, recorded as the client's home."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    home_module.set_home_loop(loop)
    try:
        yield loop
    finally:
        home_module.set_home_loop(None)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


class TestOnHomeLoop:
    def test_call_from_a_worker_thread_runs_on_the_home_loop(self, home_loop):
        client = _Client()
        backend = _Backend(client)

        # A threadpool thread with no loop: the bridge runs asyncio.run here.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(_cache_sync_run, backend.read("k")).result(5)

        assert result == "k"
        assert client.loops == [home_loop]

    def test_call_bridged_from_the_home_thread_uses_a_one_off_client(self, home_loop):
        _Client.made.clear()
        client = _Client()
        backend = _Backend(client)

        async def sync_code_on_the_home_loop() -> str:
            # Sync code on the loop thread blocks it while the bridge runs:
            # handing the call back to this loop would deadlock.
            return str(_cache_sync_run(backend.read("k"), timeout=2))

        started = time.monotonic()
        result = asyncio.run_coroutine_threadsafe(
            sync_code_on_the_home_loop(), home_loop
        ).result(5)

        assert result == "k"
        assert time.monotonic() - started < 1.5
        assert client.loops == []
        (one_off,) = [made for made in _Client.made if made is not client]
        assert one_off.connection_pool.connection_kwargs == {"host": "valkey"}
        assert one_off.closed and one_off.loops[0] is not home_loop

    def test_without_a_home_loop_the_call_runs_where_it_is(self):
        client = _Client()
        assert asyncio.run(_Backend(client).read("k")) == "k"
        assert len(client.loops) == 1


class TestBridgeTimeout:
    def test_a_timed_out_call_does_not_wait_for_the_worker(self):
        async def slow() -> None:
            await asyncio.sleep(1.5)

        async def on_a_loop() -> float:
            started = time.monotonic()
            with pytest.raises(concurrent.futures.TimeoutError):
                _cache_sync_run(slow(), timeout=0.1)
            return time.monotonic() - started

        assert asyncio.run(on_a_loop()) < 1.0


class TestOnlyConfiguredTables:
    @pytest.mark.asyncio
    async def test_unconfigured_table_is_a_miss_and_a_no_op(self):
        client = AsyncMock()
        client.pipeline = MagicMock()
        cache = ValkeyEntityCache(client)
        cache.configure_entity("user")

        assert cache.caches("user") and not cache.caches("encounters")
        assert await cache.get_by_id("encounters", "e1") is None
        assert await cache.get_by_field("encounters", "name", "x") is None
        await cache.put("encounters", "e1", {"id": "e1"})

        client.get.assert_not_awaited()
        client.pipeline.assert_not_called()

    def test_manager_caches_only_configured_tables(self, monkeypatch):
        cache = ValkeyEntityCache(AsyncMock())
        cache.configure_entity("user")
        monkeypatch.setattr(manager_module, "_entity_cache", cache)

        def manager_for(table: str) -> Any:
            return SimpleNamespace(
                _cache_disabled=False,
                Model=SimpleNamespace(model_fields={}),
                DB=SimpleNamespace(__tablename__=table),
            )

        caches = AbstractBLLManager._caches_entities.fget
        assert caches(manager_for("user")) is True
        assert caches(manager_for("encounters")) is False


class TestWiring:
    @pytest.fixture(autouse=True)
    def _restore(self):
        import zephyrex.lib.InboundSecurity as inbound
        import zephyrex.lib.ReplayCache as replay
        import zephyrex.lib.ResponseCache as response
        import zephyrex.logic.EventBus as eventbus

        saved = (
            (manager_module, "_entity_cache", manager_module._entity_cache),
            (replay, "_GLOBAL_REPLAY_CACHE", replay._GLOBAL_REPLAY_CACHE),
            (response, "_response_cache", response._response_cache),
            (inbound, "_rate_limit_counter", inbound._rate_limit_counter),
            (inbound, "_lockout_backend", inbound._lockout_backend),
            (home_module, "_home_loop", home_module._home_loop),
        )
        # The wiring swaps the event bus and closes the one it replaced: give
        # it a bus of its own, and put the real one back through set_event_bus
        # so followers move back with it.
        previous_bus = eventbus.set_event_bus(eventbus.InMemoryEventBus())
        try:
            yield
        finally:
            for module, name, value in saved:
                setattr(module, name, value)
            eventbus.set_event_bus(previous_bus)

    def test_entity_cache_switch_off(self, monkeypatch):
        from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
            EXT_DatabaseMemory,
        )
        from zephyrex.lib import Environment

        monkeypatch.setattr(Environment.settings, "VALKEY_ENTITY_CACHE", "false")
        with patch("zephyrex.logic.AbstractLogicManager.set_entity_cache") as setter:
            EXT_DatabaseMemory.wire_framework_backends(AsyncMock())
        setter.assert_not_called()

    def test_wiring_records_the_home_loop(self):
        from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
            EXT_DatabaseMemory,
        )

        async def wire() -> asyncio.AbstractEventLoop:
            EXT_DatabaseMemory.wire_framework_backends(AsyncMock())
            return asyncio.get_running_loop()

        loop = asyncio.run(wire())
        assert home_module.get_home_loop() is loop


class _StreamsClient(_Client):
    async def xadd(self, topic: str, fields: dict) -> None:
        self.loops.append(asyncio.get_running_loop())

    async def publish(self, channel: str, payload: bytes) -> None:
        self.loops.append(asyncio.get_running_loop())


class TestStreamsTransportOffItsHomeLoop:
    """rpg-ai dev, 2026-12-14: an event published from a passing loop left a
    pooled connection on it, collected after the loop closed ("Event loop is
    closed" in StreamWriter.__del__)."""

    def _transport(self, client: _Client) -> Any:
        from zephyrex.extensions.database_memory.PRV_Valkey import (
            _ValkeyStreamsTransport,
        )

        class Provider:
            @staticmethod
            def connect(instance: Any) -> Any:
                return client

        return _ValkeyStreamsTransport(Provider, object(), "group")

    def test_a_send_on_a_passing_loop_uses_a_one_off_client(self, home_loop):
        _Client.made.clear()
        shared = _StreamsClient()
        transport = self._transport(shared)

        async def publish() -> None:
            await transport.send("topic", b"{}")
            await transport.broadcast("topic", b"{}")

        asyncio.run(publish())

        assert shared.loops == []
        one_offs = [made for made in _Client.made if made is not shared]
        assert len(one_offs) == 2
        assert all(made.closed for made in one_offs)

    def test_a_send_on_the_home_loop_uses_the_shared_client(self, home_loop):
        _Client.made.clear()
        shared = _StreamsClient()
        transport = self._transport(shared)

        sent = asyncio.run_coroutine_threadsafe(
            transport.send("topic", b"{}"), home_loop
        )
        sent.result(5)

        assert shared.loops == [home_loop]
        assert [made for made in _Client.made if made is not shared] == []

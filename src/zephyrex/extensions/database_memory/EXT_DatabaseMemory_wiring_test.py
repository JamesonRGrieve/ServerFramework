# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for EXT_DatabaseMemory.wire_framework_backends()."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
    EXT_DatabaseMemory,
)


def _make_mock_client():
    client = AsyncMock()
    pipe = AsyncMock()
    pipe.set = MagicMock()
    pipe.execute = AsyncMock(return_value=[True])
    client.pipeline = MagicMock(return_value=pipe)
    return client


@pytest.fixture(autouse=True)
def _restore_framework_backend_globals():
    """``wire_framework_backends()`` sets six process-global backends at once,
    but each test here patches only the one setter it asserts on — so the others
    leak a Mock-backed backend (e.g. a ``ValkeyEntityCache`` wrapping an
    ``AsyncMock``) into module globals and contaminate later tests sharing the
    xdist worker. A leaked entity cache is especially harmful: session
    enforcement (``_enforce_session_not_revoked``) then sees a truthy
    ``get_by_field`` hit and short-circuits, silently disabling enforcement in
    unrelated tests. Snapshot and restore every global these tests can touch — by
    raw module attribute, so no getter lazy-init or setter side effect fires."""
    import zephyrex.lib.InboundSecurity as _inbound
    import zephyrex.lib.PoolSlots as _pool_slots
    import zephyrex.lib.ReplayCache as _replay
    import zephyrex.lib.ResponseCache as _response
    import zephyrex.logic.AbstractLogicManager as _alm
    import zephyrex.logic.EventBus as _eventbus

    saved = (
        (_alm, "_entity_cache", _alm._entity_cache),
        (_replay, "_GLOBAL_REPLAY_CACHE", _replay._GLOBAL_REPLAY_CACHE),
        (_response, "_response_cache", _response._response_cache),
        (_inbound, "_rate_limit_counter", _inbound._rate_limit_counter),
        (_inbound, "_lockout_backend", _inbound._lockout_backend),
        (_pool_slots, "_POOL_SLOTS", _pool_slots._POOL_SLOTS),
    )
    # The wiring swaps the event bus and closes the in-memory one it replaced:
    # each test gets a bus of its own, and the real one comes back through
    # set_event_bus, so followers move back with it.
    previous_bus = _eventbus.set_event_bus(_eventbus.InMemoryEventBus())
    try:
        yield
    finally:
        for module, name, value in saved:
            setattr(module, name, value)
        _eventbus.set_event_bus(previous_bus)


class TestWireFrameworkBackends:
    def test_wires_rate_limit_counter(self):
        client = _make_mock_client()
        with patch("zephyrex.lib.InboundSecurity.set_rate_limit_counter") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)

        mock_set.assert_called_once()
        from zephyrex.extensions.database_memory.ValkeyRateLimitCounter import (
            ValkeyRateLimitCounter,
        )

        assert isinstance(mock_set.call_args[0][0], ValkeyRateLimitCounter)

    def test_wires_replay_cache(self):
        client = _make_mock_client()
        with patch("zephyrex.lib.ReplayCache.set_replay_cache") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)

        mock_set.assert_called_once()
        from zephyrex.extensions.database_memory.ValkeyReplayCache import (
            ValkeyReplayCache,
        )

        assert isinstance(mock_set.call_args[0][0], ValkeyReplayCache)

    def test_wires_pool_slots(self):
        client = _make_mock_client()
        with patch("zephyrex.lib.PoolSlots.set_pool_slots") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)

        mock_set.assert_called_once()
        from zephyrex.extensions.database_memory.ValkeyPoolSlots import (
            ValkeyPoolSlots,
        )

        assert isinstance(mock_set.call_args[0][0], ValkeyPoolSlots)

    def test_wires_entity_cache(self):
        client = _make_mock_client()
        with patch("zephyrex.logic.AbstractLogicManager.set_entity_cache") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)

        mock_set.assert_called_once()
        from zephyrex.extensions.database_memory.ValkeyEntityCache import (
            ValkeyEntityCache,
        )

        assert isinstance(mock_set.call_args[0][0], ValkeyEntityCache)

    def test_caches_no_table_it_never_cached(self):
        """Team, role and permission were configured by names no table has,
        so they never cached: they are not configured at all (by singular or
        by real name)."""
        client = _make_mock_client()
        with patch("zephyrex.logic.AbstractLogicManager.set_entity_cache") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)
        cache = mock_set.call_args[0][0]
        for name in ("team", "role", "permission"):
            assert not cache.caches(name)
            assert not cache.caches(f"{name}s")
        # The users entry awaits SF Logic's REQUESTER_CACHE_TABLE; session
        # validity and its revocation tombstones are read by that literal name.
        assert cache._configured == {"user", "session", "session-revoked"}

    def test_a_revoked_session_is_honoured_for_15_seconds_at_most(self):
        """Auth caches "session" by that literal name (enforce_not_revoked):
        it stays configured, its TTL bounding the window a failed
        invalidation leaves; tombstones outlive it."""
        client = _make_mock_client()
        with patch("zephyrex.logic.AbstractLogicManager.set_entity_cache") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)
        cache = mock_set.call_args[0][0]
        assert cache.caches("session") and cache._ttl_for("session") == 15
        assert cache._index_fields["session"] == {"session_key"}
        assert cache.caches("session-revoked")
        assert cache._ttl_for("session-revoked") == 45

    def test_wires_response_cache(self):
        client = _make_mock_client()
        with patch("zephyrex.lib.ResponseCache.set_response_cache") as mock_set:
            EXT_DatabaseMemory.wire_framework_backends(client)

        mock_set.assert_called_once()
        from zephyrex.extensions.database_memory.ValkeyResponseCache import (
            ValkeyResponseCache,
        )

        assert isinstance(mock_set.call_args[0][0], ValkeyResponseCache)

    def test_wires_event_bus_when_inmemory(self):
        client = _make_mock_client()
        from zephyrex.logic.EventBus import (
            InMemoryEventBus,
            get_event_bus,
            set_event_bus,
        )

        original_bus = get_event_bus()
        set_event_bus(InMemoryEventBus())

        try:
            EXT_DatabaseMemory.wire_framework_backends(client)
            from zephyrex.logic.EventBus import RedisStreamsEventBus

            assert isinstance(get_event_bus(), RedisStreamsEventBus)
        finally:
            set_event_bus(original_bus)

    def test_the_swap_closes_the_bus_it_replaced_and_moves_its_followers(self):
        import asyncio

        from pydantic import BaseModel

        from zephyrex.logic.EventBus import (
            InMemoryEventBus,
            RedisStreamsEventBus,
            follow,
            get_event_bus,
        )

        class Ping(BaseModel):
            n: int

        replaced = get_event_bus()  # the fixture's own in-memory bus
        assert isinstance(replaced, InMemoryEventBus)
        got: list = []
        following = follow(Ping, got.append)
        try:
            EXT_DatabaseMemory.wire_framework_backends(_make_mock_client())
            streams = get_event_bus()
            assert isinstance(streams, RedisStreamsEventBus)
            assert following.bus is streams
            with pytest.raises(RuntimeError, match="closed"):
                asyncio.run(replaced.publish(Ping(n=1)))
        finally:
            following.stop()

    def test_does_not_replace_non_inmemory_bus(self):
        client = _make_mock_client()
        from zephyrex.logic.EventBus import (
            RedisStreamsEventBus,
            get_event_bus,
            set_event_bus,
        )
        from zephyrex.logic.EventBus import InMemoryBrokerTransport

        custom_bus = RedisStreamsEventBus(transport=InMemoryBrokerTransport())
        set_event_bus(custom_bus)

        try:
            EXT_DatabaseMemory.wire_framework_backends(client)
            assert get_event_bus() is custom_bus
        finally:
            from zephyrex.logic.EventBus import InMemoryEventBus

            set_event_bus(InMemoryEventBus())


class TestEntityCacheAccessor:
    def test_set_and_get(self):
        from zephyrex.logic.AbstractLogicManager import (
            get_entity_cache,
            set_entity_cache,
        )

        original = get_entity_cache()
        try:
            sentinel = object()
            set_entity_cache(sentinel)
            assert get_entity_cache() is sentinel
        finally:
            set_entity_cache(original)

    def test_default_is_none(self):
        from zephyrex.logic.AbstractLogicManager import (
            get_entity_cache,
            set_entity_cache,
        )

        original = get_entity_cache()
        try:
            set_entity_cache(None)
            assert get_entity_cache() is None
        finally:
            set_entity_cache(original)


class TestResponseCacheAccessor:
    def test_set_and_get(self):
        from zephyrex.lib.ResponseCache import (
            get_response_cache,
            set_response_cache,
        )

        original = get_response_cache()
        try:
            sentinel = object()
            set_response_cache(sentinel)
            assert get_response_cache() is sentinel
        finally:
            set_response_cache(original)


async def test_a_revocation_tombstone_is_stored_and_readable():
    from zephyrex.extensions.database_memory.ValkeyEntityCache_test import Store

    store = Store()
    with patch("zephyrex.logic.AbstractLogicManager.set_entity_cache") as wired:
        EXT_DatabaseMemory.wire_framework_backends(store)
    cache = wired.call_args[0][0]
    await cache.put("session-revoked", "k1", {"revoked": True})
    assert await cache.get_by_id("session-revoked", "k1") == {"revoked": True}

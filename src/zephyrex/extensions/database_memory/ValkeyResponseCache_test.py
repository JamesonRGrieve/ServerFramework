# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for ValkeyResponseCache."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from zephyrex.extensions.database_memory.ValkeyResponseCache import (
    SIGNING_CONTEXT,
    ValkeyResponseCache,
)
from zephyrex.lib.SignedValues import sign


class TestValkeyResponseCache:
    def test_cache_key_deterministic(self):
        k1 = ValkeyResponseCache.cache_key("GET", "/v1/users", "page=1", "uid1")
        k2 = ValkeyResponseCache.cache_key("GET", "/v1/users", "page=1", "uid1")
        assert k1 == k2

    def test_cache_key_varies_on_user(self):
        k1 = ValkeyResponseCache.cache_key("GET", "/v1/users", "", "uid1")
        k2 = ValkeyResponseCache.cache_key("GET", "/v1/users", "", "uid2")
        assert k1 != k2

    def test_cache_key_anon(self):
        k = ValkeyResponseCache.cache_key("GET", "/v1/users", "", None)
        assert "resp:" in k

    def test_cache_key_is_under_the_resource_and_its_generation(self):
        """A record, its sub-resources and the list share the resource, so
        one write retires them all."""
        for path in ("/v1/users", "/v1/users/123", "/v1/users/123/team"):
            assert ValkeyResponseCache.cache_key("GET", path, "", None).startswith(
                "resp:v1/users:0:"
            )
        assert ValkeyResponseCache.cache_key(
            "GET", "/v1/users", "", None, generation=4
        ).startswith("resp:v1/users:4:")

    def test_a_new_generation_is_a_new_key(self):
        first = ValkeyResponseCache.cache_key("GET", "/v1/users", "", "u", 1)
        second = ValkeyResponseCache.cache_key("GET", "/v1/users", "", "u", 2)
        assert first != second

    def test_etag_for(self):
        e1 = ValkeyResponseCache.etag_for('{"id": 1}')
        e2 = ValkeyResponseCache.etag_for('{"id": 1}')
        assert e1 == e2
        assert e1.startswith('"') and e1.endswith('"')

    def test_etag_differs_for_different_body(self):
        e1 = ValkeyResponseCache.etag_for('{"id": 1}')
        e2 = ValkeyResponseCache.etag_for('{"id": 2}')
        assert e1 != e2

    @pytest.mark.asyncio
    async def test_get_hit(self):
        client = AsyncMock()
        payload = {
            "status_code": 200,
            "body": '{"ok": true}',
            "headers": {},
            "etag": '"abc"',
        }
        client.get = AsyncMock(
            return_value=sign(
                "resp:test", json.dumps(payload).encode(), SIGNING_CONTEXT
            )
        )
        cache = ValkeyResponseCache(client)

        result = await cache.get("resp:test")

        assert result["status_code"] == 200
        assert result["body"] == '{"ok": true}'

    @pytest.mark.asyncio
    async def test_get_miss(self):
        client = AsyncMock()
        client.get = AsyncMock(return_value=None)
        cache = ValkeyResponseCache(client)

        result = await cache.get("resp:test")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_error_returns_none(self):
        client = AsyncMock()
        client.get = AsyncMock(side_effect=ConnectionError("down"))
        cache = ValkeyResponseCache(client)

        result = await cache.get("resp:test")

        assert result is None

    @pytest.mark.asyncio
    async def test_put(self):
        client = AsyncMock()
        cache = ValkeyResponseCache(client, default_ttl=30)

        await cache.put("resp:k", 200, '{"ok":true}', {"X-Custom": "1"}, ttl=45)

        client.set.assert_awaited_once()
        call_args = client.set.call_args
        assert call_args.kwargs.get("ex") == 45 or call_args[1].get("ex") == 45

    @pytest.mark.asyncio
    async def test_put_default_ttl(self):
        client = AsyncMock()
        cache = ValkeyResponseCache(client, default_ttl=30)

        await cache.put("resp:k", 200, "{}", {})

        call_args = client.set.call_args
        assert call_args.kwargs.get("ex") == 30 or call_args[1].get("ex") == 30

    @pytest.mark.asyncio
    async def test_invalidate_prefix_bumps_the_resource_generation(self):
        client = AsyncMock()
        cache = ValkeyResponseCache(client)

        await cache.invalidate_prefix("/v1/users/123")

        client.incr.assert_awaited_once_with("resp:gen:v1/users")
        client.scan_iter.assert_not_called()

    @pytest.mark.asyncio
    async def test_key_for_reads_the_current_generation(self):
        client = AsyncMock()
        client.get.return_value = b"7"
        cache = ValkeyResponseCache(client)

        key = await cache.key_for("GET", "/v1/users", "", "u")

        client.get.assert_awaited_once_with("resp:gen:v1/users")
        assert key == ValkeyResponseCache.cache_key("GET", "/v1/users", "", "u", 7)

    @pytest.mark.asyncio
    async def test_key_for_starts_at_generation_zero(self):
        client = AsyncMock()
        client.get.return_value = None
        key = await ValkeyResponseCache(client).key_for("GET", "/v1/users", "", None)
        assert key.startswith("resp:v1/users:0:")

    @pytest.mark.asyncio
    async def test_an_unreadable_generation_raises(self):
        client = AsyncMock()
        client.get.side_effect = ConnectionError("down")
        with pytest.raises(ConnectionError):
            await ValkeyResponseCache(client).key_for("GET", "/v1/users", "", None)

    @pytest.mark.asyncio
    async def test_a_failed_invalidation_raises_when_asked(self):
        client = AsyncMock()
        client.incr.side_effect = ConnectionError("down")
        with pytest.raises(ConnectionError):
            await ValkeyResponseCache(client).invalidate_prefix(
                "/v1/users", raise_errors=True
            )

    @pytest.mark.asyncio
    async def test_a_failed_invalidation_is_otherwise_a_warning(self, caplog):
        client = AsyncMock()
        client.incr.side_effect = ConnectionError("down")
        with caplog.at_level("WARNING"):
            await ValkeyResponseCache(client).invalidate_prefix("/v1/users")
        assert "v1/users" in caplog.text


# --- a generation only goes up ---------------------------------------------


class _Store:
    """The commands the cache uses, in memory, with Valkey's semantics."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.incrby_calls = 0

    async def get(self, key: str):
        return self.data.get(key)

    async def set(self, key: str, value, ex=None) -> None:
        self.data[key] = value

    async def incr(self, key: str) -> int:
        self.data[key] = int(self.data.get(key) or 0) + 1
        return int(self.data[key])

    async def incrby(self, key: str, amount: int) -> int:
        self.incrby_calls += 1
        self.data[key] = int(self.data.get(key) or 0) + amount
        return int(self.data[key])


GEN = "resp:gen:v1/team"


async def _key(cache: ValkeyResponseCache) -> str:
    return await cache.key_for("GET", "/v1/team", "", "u1")


@pytest.mark.asyncio
async def test_a_decremented_generation_does_not_bring_back_a_retired_entry(
    caplog,
):
    """A Valkey writer who decrements the counter makes a retired
    generation current again: its entries were written by the cache itself
    (and are signed), so they would be served stale until their TTL. The
    cache raises the counter past the highest generation it read instead."""
    store = _Store()
    cache = ValkeyResponseCache(store)
    retired = await _key(cache)
    await cache.put(retired, 200, '{"stale": true}', {})
    await cache.invalidate_prefix("/v1/team")
    assert await _key(cache) != retired

    store.data[GEN] = int(store.data[GEN]) - 1  # rolled back to the retired one
    with caplog.at_level("WARNING"):
        now = await _key(cache)

    # Checked first: on a cache without the repair this is the retired
    # entry, signed under its own key, served again.
    assert await cache.get(now) is None
    assert now != retired
    assert int(store.data[GEN]) > 1
    assert "went back" in caplog.text


@pytest.mark.asyncio
async def test_a_flushed_counter_is_repaired_and_invalidation_still_works():
    """After a flush the counter restarts at 0. Refusing the lower value
    would leave every new bump below the mark and invalidation dead; the
    counter is raised past the mark, and a later write still retires."""
    store = _Store()
    cache = ValkeyResponseCache(store)
    for _ in range(3):
        await cache.invalidate_prefix("/v1/team")
    before_flush = await _key(cache)

    store.data.clear()
    after_flush = await _key(cache)
    assert after_flush != before_flush
    assert int(store.data[GEN]) > 3

    await cache.put(after_flush, 200, '{"n": 1}', {})
    await cache.invalidate_prefix("/v1/team")
    retired_again = after_flush
    assert await _key(cache) != retired_again
    assert await cache.get(await _key(cache)) is None


@pytest.mark.asyncio
async def test_a_normal_bump_is_read_as_is():
    """Generations that only go up are used as read: no repair, no extra
    increments."""
    store = _Store()
    cache = ValkeyResponseCache(store)
    keys = []
    for _ in range(4):
        keys.append(await _key(cache))
        await cache.invalidate_prefix("/v1/team")
    assert [k.split(":")[2] for k in keys] == ["0", "1", "2", "3"]
    assert store.incrby_calls == 0
    assert int(store.data[GEN]) == 4

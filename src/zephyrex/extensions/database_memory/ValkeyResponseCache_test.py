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

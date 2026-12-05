# SPDX-License-Identifier: AGPL-3.0-or-later
"""Valkey-backed HTTP response cache.

Caches full JSON responses keyed by (method, path, query, requester_id).
Supports Cache-Control compliance (no-cache / no-store), ETag generation,
and conditional request handling (If-None-Match → 304).

A response is cached under its resource (the path's first two segments,
``v1/team`` for ``/v1/team`` and ``/v1/team/123/user`` alike), the
resource's current generation and a SHA-256 hash of the request identity:
``resp:<resource>:<generation>:<hash>``. A write to the resource bumps its
generation (one ``INCR`` of ``resp:gen:<resource>``), so every response
cached under it, its lists and its records alike, is no longer found; the
old entries expire with their TTL. It replaced a ``SCAN`` for the written
path's own keys, which left the resource's cached lists stale.

Every entry is signed under its key (``zephyrex.lib.SignedValues``, context
``zephyrex-response-cache``). Whoever else can write this Valkey (a shared
instance, another app) could otherwise plant a response under a key it can
compute (method, path, query and a user id are all it needs) and have it
served to that user as the API's answer. An entry that does not verify,
unsigned, altered or moved from another key, is a miss: the request is
served from its source and the fresh response is cached over it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional, cast

from zephyrex.lib.ResponseCache import cache_resource
from zephyrex.lib.SignedValues import sign, verify

_logger = logging.getLogger(__name__)

_DEFAULT_TTL = 60

SIGNING_CONTEXT = "zephyrex-response-cache"


class ValkeyResponseCache:
    """Full HTTP response cache backed by Valkey."""

    def __init__(self, client: Any, default_ttl: int = _DEFAULT_TTL) -> None:
        self._client = client
        self._default_ttl = default_ttl

    @staticmethod
    def cache_key(
        method: str,
        path: str,
        query: str,
        requester_id: str | None,
        generation: int = 0,
    ) -> str:
        """Deterministic, tenant-safe cache key, under the path's resource
        and that resource's generation."""
        raw = f"{method}:{path}:{query}:{requester_id or 'anon'}"
        digest = hashlib.sha256(raw.encode()).hexdigest()
        return f"resp:{cache_resource(path)}:{generation}:{digest}"

    @staticmethod
    def generation_key(resource: str) -> str:
        return f"resp:gen:{resource}"

    async def key_for(
        self, method: str, path: str, query: str, requester_id: str | None
    ) -> str:
        """The key a response to this request is cached under now. Raises
        when the resource's generation can't be read: the caller then
        serves from the source rather than guess a generation."""
        raw = await self._client.get(self.generation_key(cache_resource(path)))
        generation = int(raw) if raw is not None else 0
        return self.cache_key(method, path, query, requester_id, generation)

    @staticmethod
    def etag_for(body: str) -> str:
        return f'"{hashlib.sha256(body.encode()).hexdigest()}"'

    async def get(self, key: str) -> dict | None:
        """Return cached response dict or None."""
        try:
            raw = await self._client.get(key)
            if raw is None:
                return None
            if isinstance(raw, str):
                raw = raw.encode()
            payload = verify(key, raw, SIGNING_CONTEXT)
            if payload is None:
                # Debug, not warning: after an upgrade every entry written
                # before signing misses this way until its TTL ends.
                _logger.debug(
                    "ValkeyResponseCache: an unsigned or altered entry at %s", key
                )
                return None
            return cast(dict, json.loads(payload))
        except Exception as exc:
            _logger.debug("ValkeyResponseCache.get error: %s", exc)
            return None

    async def put(
        self,
        key: str,
        status_code: int,
        body: str,
        headers: dict,
        ttl: int | None = None,
    ) -> None:
        """Cache a response."""
        effective_ttl = ttl if ttl is not None else self._default_ttl
        try:
            payload = json.dumps(
                {
                    "status_code": status_code,
                    "body": body,
                    "headers": headers,
                    "etag": self.etag_for(body),
                }
            )
            await self._client.set(
                key, sign(key, payload.encode(), SIGNING_CONTEXT), ex=effective_ttl
            )
        except Exception as exc:
            _logger.debug("ValkeyResponseCache.put error: %s", exc)

    async def invalidate_prefix(
        self, path_prefix: str, *, raise_errors: bool = False
    ) -> None:
        """Retire every response cached under ``path_prefix``'s resource by
        bumping its generation. A failure is logged as a warning, or raised
        when ``raise_errors`` (the write path retries, then fails the
        resource's cache closed)."""
        resource = cache_resource(path_prefix)
        try:
            await self._client.incr(self.generation_key(resource))
        except Exception as exc:
            if raise_errors:
                raise
            _logger.warning(
                "Response cache invalidation of %s failed: %s", resource, exc
            )

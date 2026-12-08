# SPDX-License-Identifier: AGPL-3.0-or-later
"""Valkey-backed sliding-window rate-limit counter.

Implements the ``incr(key, window_seconds) -> int`` contract expected by
``InboundSecurity.set_rate_limit_counter()``. Uses a sorted set per key
with timestamps as scores; a Lua script atomically prunes expired entries,
adds the current timestamp, returns the count, and sets a GC-safety TTL.

Cross-process by design: every worker sharing the same Valkey instance
sees a unified view of rate-limit state, eliminating the per-process
split that ``_InMemoryCounter`` suffers under multi-worker uvicorn.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from zephyrex.extensions.database_memory.ValkeyHomeLoop import on_home_loop
from zephyrex.logic.AbstractLogicManager import _cache_sync_run

_logger = logging.getLogger(__name__)

# The most an increment may take: past it the request fails open, as when the
# counter is down, rather than wait on Valkey.
INCR_TIMEOUT_SECONDS = 2.0

_LUA_INCR = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local cutoff = now - window

redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
redis.call('ZADD', key, now, now .. ':' .. math.random(1, 1000000))
local count = redis.call('ZCARD', key)
redis.call('EXPIRE', key, window + 1)
return count
"""


class ValkeyRateLimitCounter:
    """Cross-process sliding-window rate-limit counter backed by Valkey.

    ``RateLimitMiddleware`` awaits ``aincr`` on the request's own loop, which
    owns the shared client, so a request never blocks the loop or opens a
    connection of its own. The synchronous ``incr`` / ``reset`` serve sync
    callers through the shared ``_cache_sync_run`` bridge.
    """

    def __init__(self, client: Any, key_prefix: str = "rl:") -> None:
        self._client = client
        self._prefix = key_prefix
        self._script_sha: Optional[str] = None

    def _full_key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    async def _ensure_script(self) -> str:
        if self._script_sha is None:
            self._script_sha = await self._client.script_load(_LUA_INCR)
        return self._script_sha

    @on_home_loop
    async def _async_incr(self, key: str, window_seconds: int) -> int:
        full_key = self._full_key(key)
        now = time.time()
        try:
            sha = await self._ensure_script()
            result = await self._client.evalsha(
                sha, 1, full_key, str(now), str(window_seconds)
            )
        except Exception:
            result = await self._client.eval(
                _LUA_INCR, 1, full_key, str(now), str(window_seconds)
            )
        return int(result)

    async def aincr(self, key: str, window_seconds: int) -> int:
        """Sliding-window increment on the calling loop. Returns the
        post-increment count; raises ``TimeoutError`` past
        ``INCR_TIMEOUT_SECONDS``."""
        async with asyncio.timeout(INCR_TIMEOUT_SECONDS):
            return int(await self._async_incr(key, window_seconds))

    def incr(self, key: str, window_seconds: int) -> int:
        """Synchronous sliding-window increment. Returns post-increment count."""
        return int(_cache_sync_run(self._async_incr(key, window_seconds)))

    @on_home_loop
    async def _async_reset(self, key: Optional[str]) -> None:
        if key is None:
            async for k in self._client.scan_iter(match=f"{self._prefix}*"):
                await self._client.delete(k)
        else:
            await self._client.delete(self._full_key(key))

    def reset(self, key: Optional[str] = None) -> None:
        """Reset one or all rate-limit buckets."""
        # A full reset may fan out a scan-and-delete over every bucket, so it
        # keeps the wider 5s ceiling the inline copy used rather than the 2s
        # default carried by ``incr``.
        _cache_sync_run(self._async_reset(key), timeout=5)


class ValkeyLockoutBackend:
    """Lockout state in Valkey, shared by every worker
    (``InboundSecurity.set_lockout_backend``): failures counted in the same
    sliding-window sorted set as the rate-limit counter, a lock as a key
    with a time to live. Without it each worker keeps its own count, and N
    workers give an attacker N times the policy's guesses."""

    def __init__(self, client: Any, key_prefix: str = "lockout:") -> None:
        self._client = client
        self._prefix = key_prefix
        self._counter = ValkeyRateLimitCounter(client, key_prefix=key_prefix)

    def _full_key(self, key: str) -> str:
        return f"{self._prefix}{key}"

    def incr(self, key: str, window_seconds: int) -> int:
        return self._counter.incr(key, window_seconds)

    @on_home_loop
    async def _async_lock(self, key: str, milliseconds: int) -> None:
        await self._client.set(self._full_key(key), "1", px=milliseconds)

    def lock(self, key: str, seconds: float) -> None:
        _cache_sync_run(
            self._async_lock(key, max(1, int(seconds * 1000))),
            timeout=INCR_TIMEOUT_SECONDS,
        )

    @on_home_loop
    async def _async_pttl(self, key: str) -> Any:
        return await self._client.pttl(self._full_key(key))

    def locked_for(self, key: str) -> Optional[float]:
        """Seconds left on ``key``'s lock: only a positive PTTL is a lock.
        -2 (no key) and -1 (a key with no expiry, which ``lock`` never
        writes) are not. An answer that is not an integer is an error, so
        the tracker falls back to its own state instead of reading it as
        a lock."""
        left = _cache_sync_run(self._async_pttl(key), timeout=INCR_TIMEOUT_SECONDS)
        if isinstance(left, bool) or not isinstance(left, int):
            raise TypeError(f"PTTL answered {type(left).__name__}, not an integer")
        if left == -1:
            # ``lock`` always sets a TTL: something else wrote this key.
            _logger.warning(
                "Lockout key %s has no expiry; not treated as a lock",
                self._full_key(key),
            )
        return left / 1000 if left > 0 else None

    @on_home_loop
    async def _async_clear(self, keys: tuple[str, ...]) -> None:
        if keys:
            await self._client.delete(*(self._full_key(key) for key in keys))

    def clear(self, *keys: str) -> None:
        _cache_sync_run(self._async_clear(keys), timeout=INCR_TIMEOUT_SECONDS)

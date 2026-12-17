# SPDX-License-Identifier: AGPL-3.0-or-later
"""Valkey-backed pool slots (``lib.PoolSlots``), shared by every worker.

A pool is a sorted set of holders scored by the time their lease ends, in
the server's clock, so workers' clocks never disagree about it. One script
drops ended leases, renews a holder's lease or takes a free slot, all
atomically.
"""

from __future__ import annotations

from typing import Any

from zephyrex.extensions.database_memory.ValkeyHomeLoop import client_here
from zephyrex.lib.PoolSlots import PoolSlots

_TAKE = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local holder = ARGV[2]
local lease = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if not redis.call('ZSCORE', key, holder) and redis.call('ZCARD', key) >= limit then
    return 0
end
redis.call('ZADD', key, now + lease, holder)
redis.call('PEXPIRE', key, lease * 2)
return 1
"""

_HELD = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
return redis.call('ZCARD', KEYS[1])
"""


class ValkeyPoolSlots(PoolSlots):
    """Pool slots in Valkey, one sorted set per pool."""

    def __init__(self, client: Any, prefix: str = "pool-slots:") -> None:
        self._client = client
        self._prefix = prefix

    def _key(self, pool: str) -> str:
        return f"{self._prefix}{pool}"

    async def take(self, pool: str, limit: int, holder: str, lease: float) -> bool:
        async with client_here(self._client) as client:
            taken = await client.eval(
                _TAKE, 1, self._key(pool), limit, holder, max(1, int(lease * 1000))
            )
        return bool(int(taken))

    async def give_back(self, pool: str, holder: str) -> None:
        async with client_here(self._client) as client:
            await client.zrem(self._key(pool), holder)

    async def held(self, pool: str) -> int:
        async with client_here(self._client) as client:
            return int(await client.eval(_HELD, 1, self._key(pool)))

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Pool slots: at most ``limit`` holders of a pool at once, in one process
and, through Valkey, across every worker (rpg-ai, 2026-12-16: decision
calls capped per worker queued at one worker's cap while others idled)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

import zephyrex.extensions.database_memory.ValkeyHomeLoop as home_loop
import zephyrex.lib.PoolSlots as PS
from zephyrex.extensions.database_memory.ValkeyBroadcast_test import (
    VALKEY_SERVER,
    valkey_url,  # noqa: F401 - the fixture, used by name
)
from zephyrex.extensions.database_memory.ValkeyPoolSlots import ValkeyPoolSlots

HOLD_SECONDS = 0.15


@pytest.fixture(autouse=True)
def _own_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test has this process's slots to itself and no shared backend."""
    monkeypatch.setattr(PS, "_LOCAL", PS.InMemoryPoolSlots())
    monkeypatch.setattr(PS, "_POOL_SLOTS", None)
    monkeypatch.setattr(home_loop, "_home_loop", None)


async def _most_at_once(pool: str, limit: int, callers: int) -> int:
    holding = 0
    most = 0

    async def call() -> None:
        nonlocal holding, most
        async with PS.pool_slot(pool, limit):
            holding += 1
            most = max(most, holding)
            await asyncio.sleep(HOLD_SECONDS / 3)
            holding -= 1

    await asyncio.gather(*(call() for _ in range(callers)))
    return most


def test_no_more_than_the_limit_hold_a_slot_at_once() -> None:
    assert asyncio.run(_most_at_once("decide", 3, 12)) == 3


def test_every_slot_is_given_back() -> None:
    asyncio.run(_most_at_once("decide", 2, 6))
    assert asyncio.run(PS.get_pool_slots().held("decide")) == 0


def test_a_slot_is_given_back_when_the_call_fails() -> None:
    async def failing() -> None:
        async with PS.pool_slot("decide", 1):
            raise RuntimeError("the pool refused")

    with pytest.raises(RuntimeError):
        asyncio.run(failing())
    assert asyncio.run(PS.get_pool_slots().held("decide")) == 0


def test_pools_are_counted_apart() -> None:
    async def both() -> None:
        async with PS.pool_slot("decide:d1", 1):
            async with PS.pool_slot("decide:d2", 1):
                pass

    asyncio.run(asyncio.wait_for(both(), 2))


def test_a_waiter_with_a_timeout_gives_up() -> None:
    async def blocked() -> None:
        async with PS.pool_slot("decide", 1):
            async with PS.pool_slot("decide", 1, timeout=0.1):
                pass

    with pytest.raises(PS.PoolSlotsUnavailable):
        asyncio.run(blocked())


def test_a_holder_that_stops_renewing_frees_its_slot_when_its_lease_ends() -> None:
    slots = PS.get_pool_slots()

    async def check() -> None:
        assert await slots.take("decide", 1, "dead worker", 0.05)
        assert not await slots.take("decide", 1, "live worker", 0.05)
        await asyncio.sleep(0.1)
        assert await slots.take("decide", 1, "live worker", 0.05)

    asyncio.run(check())


def test_a_held_slot_is_renewed_past_its_lease() -> None:
    async def check() -> None:
        async with PS.pool_slot("decide", 1, lease=0.06):
            await asyncio.sleep(0.2)
            assert not await PS.get_pool_slots().take("decide", 1, "other", 0.06)

    asyncio.run(check())


def test_slots_are_shared_by_the_loops_of_one_process() -> None:
    """rpg-ai's decide calls come from more than one loop in a worker."""
    import threading

    most = 0
    holding = 0
    guard = threading.Lock()

    def loop_of_callers() -> None:
        async def call() -> None:
            nonlocal most, holding
            async with PS.pool_slot("decide", 2):
                with guard:
                    holding += 1
                    most = max(most, holding)
                await asyncio.sleep(HOLD_SECONDS / 3)
                with guard:
                    holding -= 1

        async def callers() -> None:
            await asyncio.gather(*(call() for _ in range(4)))

        asyncio.run(callers())

    threads = [threading.Thread(target=loop_of_callers) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert most == 2


class _Broken(PS.PoolSlots):
    async def take(self, pool: str, limit: int, holder: str, lease: float) -> bool:
        raise ConnectionError("valkey is down")

    async def give_back(self, pool: str, holder: str) -> None:
        raise ConnectionError("valkey is down")


def test_a_failing_shared_backend_falls_back_to_this_processs_slots() -> None:
    PS.set_pool_slots(_Broken())
    assert asyncio.run(_most_at_once("decide", 2, 6)) == 2
    assert asyncio.run(PS._LOCAL.held("decide")) == 0


def test_a_limit_below_one_is_refused() -> None:
    async def zero() -> None:
        async with PS.pool_slot("decide", 0):
            pass

    with pytest.raises(ValueError):
        asyncio.run(zero())


# Real Valkey: the limit holds across processes, as across uvicorn workers.


def _client(url: str) -> Any:
    from redis import asyncio as redis_asyncio

    return redis_asyncio.from_url(url, decode_responses=False)


def _worker(
    url: str, limit: int, callers: int, intervals: list[tuple[float, float]]
) -> None:
    """One worker: its own client on its own loop, sharing nothing with the
    others but Valkey. Its callers take slots of the shared pool and record
    when each held one."""

    async def run() -> None:
        client = _client(url)
        slots = ValkeyPoolSlots(client)

        async def call() -> None:
            async with PS.pool_slot("decide:d1", limit, backend=slots):
                start = time.monotonic()
                await asyncio.sleep(HOLD_SECONDS)
                intervals.append((start, time.monotonic()))

        try:
            await asyncio.gather(*(call() for _ in range(callers)))
        finally:
            await client.aclose()

    asyncio.run(run())


def _most_overlapping(intervals: list[tuple[float, float]]) -> int:
    edges = sorted(
        [(start, 1) for start, _ in intervals] + [(end, -1) for _, end in intervals]
    )
    most = holding = 0
    for _, step in edges:
        holding += step
        most = max(most, holding)
    return most


@pytest.mark.skipif(not VALKEY_SERVER, reason="no valkey-server")
def test_the_limit_holds_across_workers(valkey_url: str) -> None:  # noqa: F811
    """Three workers of four callers each, one limit of 3 between them: at most
    3 hold a slot at once, and every call is made."""
    import threading

    intervals: list[tuple[float, float]] = []
    workers = [
        threading.Thread(target=_worker, args=(valkey_url, 3, 4, intervals))
        for _ in range(3)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
    assert len(intervals) == 12
    assert _most_overlapping(intervals) == 3


@pytest.mark.skipif(not VALKEY_SERVER, reason="no valkey-server")
def test_valkey_frees_a_dead_holders_slot_when_its_lease_ends(
    valkey_url: str,  # noqa: F811
) -> None:
    async def check() -> None:
        client = _client(valkey_url)
        slots = ValkeyPoolSlots(client)
        try:
            assert await slots.take("decide:d1", 1, "dead worker", 0.05)
            assert not await slots.take("decide:d1", 1, "live worker", 0.05)
            assert await slots.held("decide:d1") == 1
            await asyncio.sleep(0.1)
            assert await slots.take("decide:d1", 1, "live worker", 0.05)
            await slots.give_back("decide:d1", "live worker")
            assert await slots.held("decide:d1") == 0
        finally:
            await client.aclose()

    asyncio.run(check())

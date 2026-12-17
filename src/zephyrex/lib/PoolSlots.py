# SPDX-License-Identifier: AGPL-3.0-or-later
"""Slots in a shared pool: at most ``limit`` holders of one pool at once,
across every worker that shares the backend.

A per-worker semaphore caps each worker on its own, so one worker queues at
its cap while others sit idle (rpg-ai, 2026-12-16: decision calls capped at
4 per worker over 8 workers queued up to 6.2 s while the d1 pool, whose
useful depth is about 14 in all, had room). One limit for the pool, held
in Valkey, removes that unevenness::

    async with pool_slot("decide:d1", limit=14):
        reply = await post(...)

Hold a slot only around the call to the pool, so the limit counts calls in
flight; order and priorities stay with the caller, ahead of ``pool_slot``.

* :class:`PoolSlots`: the backend contract (take, renew and give back one
  holder's slot).
* :class:`InMemoryPoolSlots`: one process's slots, the default. Correct
  for one worker; with several, each worker gets the whole limit.
* :func:`set_pool_slots` / :func:`get_pool_slots`: the process-wide
  backend; ``database_memory`` installs the Valkey one at startup.

A slot is a lease: a holder that dies keeps its slot only until the lease
runs out, and a live holder renews its lease while it holds the slot. If
the backend fails, the slot is taken from this process's slots instead,
with a warning, so an outage never stops calls to the pool altogether.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
import uuid
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import AsyncIterator, Dict, Optional

from zephyrex.lib.Logging import logger

# How long a slot is held without a renewal before the pool counts it free.
DEFAULT_LEASE_SECONDS = 30.0
# A waiter tries again after a jittered pause, doubling up to the longest.
FIRST_WAIT_SECONDS = 0.02
LONGEST_WAIT_SECONDS = 0.25


class PoolSlotsUnavailable(Exception):
    """No slot came free within the caller's ``timeout``."""


class PoolSlots(ABC):
    """Contract: take, renew and give back one holder's slot in a pool."""

    @abstractmethod
    async def take(self, pool: str, limit: int, holder: str, lease: float) -> bool:
        """Take a slot for ``holder`` (or renew it if held): True if held."""

    @abstractmethod
    async def give_back(self, pool: str, holder: str) -> None:
        """Free ``holder``'s slot; nothing if it holds none."""

    async def held(self, pool: str) -> int:
        """How many slots of ``pool`` are held now (for tests and status)."""
        return 0


class InMemoryPoolSlots(PoolSlots):
    """One process's slots, shared by its threads and event loops."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._holders: Dict[str, Dict[str, float]] = {}

    def _live(self, pool: str, now: float) -> Dict[str, float]:
        holders = self._holders.setdefault(pool, {})
        for holder in [h for h, until in holders.items() if until <= now]:
            del holders[holder]
        return holders

    async def take(self, pool: str, limit: int, holder: str, lease: float) -> bool:
        now = time.monotonic()
        with self._lock:
            holders = self._live(pool, now)
            if holder not in holders and len(holders) >= limit:
                return False
            holders[holder] = now + lease
            return True

    async def give_back(self, pool: str, holder: str) -> None:
        with self._lock:
            self._holders.get(pool, {}).pop(holder, None)

    async def held(self, pool: str) -> int:
        with self._lock:
            return len(self._live(pool, time.monotonic()))


_POOL_SLOTS: Optional[PoolSlots] = None
_LOCAL = InMemoryPoolSlots()


def set_pool_slots(backend: Optional[PoolSlots]) -> None:
    """Install the process-wide backend (None restores the in-memory one)."""
    global _POOL_SLOTS
    _POOL_SLOTS = backend


def get_pool_slots() -> PoolSlots:
    """The installed backend, else this process's slots."""
    return _POOL_SLOTS or _LOCAL


async def _take(
    backend: PoolSlots, pool: str, limit: int, holder: str, lease: float
) -> tuple[PoolSlots, bool]:
    if backend is _LOCAL:
        return backend, await backend.take(pool, limit, holder, lease)
    try:
        return backend, await backend.take(pool, limit, holder, lease)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"Pool slots: shared backend failed ({exc}); using this process's"
            f" slots for {pool!r}"
        )
        return _LOCAL, await _LOCAL.take(pool, limit, holder, lease)


async def _renew(
    backend: PoolSlots, pool: str, limit: int, holder: str, lease: float
) -> None:
    while True:
        await asyncio.sleep(lease / 3)
        try:
            if not await backend.take(pool, limit, holder, lease):
                logger.warning(
                    f"Pool slots: {pool!r} lost a slot past its lease (the pool"
                    " was full again); the call goes on"
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Pool slots: renewing a slot of {pool!r} failed: {exc}")


@asynccontextmanager
async def pool_slot(
    pool: str,
    limit: int,
    *,
    lease: float = DEFAULT_LEASE_SECONDS,
    timeout: Optional[float] = None,
    backend: Optional[PoolSlots] = None,
) -> AsyncIterator[None]:
    """Hold one of ``limit`` slots of ``pool`` for the block, waiting for one
    to come free. Waiters are not served in order: put priorities ahead of
    this. With ``timeout``, raise :class:`PoolSlotsUnavailable` once it has
    passed with no slot. ``backend`` overrides the installed one."""
    if limit < 1:
        raise ValueError("limit is at least 1")
    holder = uuid.uuid4().hex
    deadline = None if timeout is None else time.monotonic() + timeout
    wait = FIRST_WAIT_SECONDS
    while True:
        taken_from, ok = await _take(
            backend or get_pool_slots(), pool, limit, holder, lease
        )
        if ok:
            break
        if deadline is not None and time.monotonic() >= deadline:
            raise PoolSlotsUnavailable(f"no slot of {pool!r} came free")
        await asyncio.sleep(wait * random.uniform(0.5, 1.0))
        wait = min(wait * 2, LONGEST_WAIT_SECONDS)
    renewing = asyncio.ensure_future(_renew(taken_from, pool, limit, holder, lease))
    try:
        yield
    finally:
        renewing.cancel()
        try:
            await asyncio.shield(taken_from.give_back(pool, holder))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"Pool slots: giving back a slot of {pool!r} failed ({exc}); it"
                " frees when its lease runs out"
            )

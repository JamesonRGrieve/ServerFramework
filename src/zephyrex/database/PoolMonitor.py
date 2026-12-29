# SPDX-License-Identifier: AGPL-3.0-or-later
"""Watch a worker's connection pools: how full they are, and who keeps a
connection.

Each engine a worker opens (primary and replicas, sync and async) is watched
under a name. Its numbers go to the metrics backend (``lib.Metrics``) as gauges
labelled ``pool``:

- ``database_pool_size``: connections the pool may hold open;
- ``database_pool_capacity``: the same plus its overflow, the most it can open;
- ``database_pool_in_use``: connections checked out now;
- ``database_pool_idle``: connections open and waiting;
- ``database_pool_longest_held_seconds``: how long the oldest checkout has lasted.

A checkout longer than ``DATABASE_POOL_LEAK_SECONDS`` (default 60, 0 turns it
off) is logged once as a possible leak, with the code that took the connection,
and counted in ``database_pool_leaks_total``.

There is no thread of its own: the numbers are refreshed by a checkout, at most
once every :data:`REFRESH_SECONDS`, and by every ``/metrics`` scrape. A server
that takes no connection and is not scraped therefore reports nothing new.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import event

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.lib.Metrics import get_metrics_backend

LEAK_SETTING = "DATABASE_POOL_LEAK_SECONDS"
LEAK_SECONDS_DEFAULT = 60.0
REFRESH_SECONDS = 15.0

# Frames between a checkout and the code that wanted the connection.
_PLUMBING = ("/sqlalchemy/", "/zephyrex/database/", "/contextlib.py")
_MAX_FRAMES = 60


def leak_seconds() -> float:
    """``DATABASE_POOL_LEAK_SECONDS``; 0 turns the warning off."""
    raw = (env(LEAK_SETTING) or "").strip()
    if not raw:
        return LEAK_SECONDS_DEFAULT
    try:
        seconds = float(raw)
    except ValueError:
        seconds = -1.0
    if not 0 <= seconds < float("inf"):
        raise ValueError(f"{LEAK_SETTING} must be a number of seconds, 0 or more")
    return seconds


def taken_by() -> str:
    """``file:line`` of the nearest caller outside the database plumbing. An
    async engine checks out in a greenlet, whose frames may end before it."""
    frame = sys._getframe(1)
    for _ in range(_MAX_FRAMES):
        path = frame.f_code.co_filename.replace("\\", "/")
        if not any(part in path for part in _PLUMBING):
            return f"{path}:{frame.f_lineno}"
        if frame.f_back is None:
            break
        frame = frame.f_back
    return "unknown"


@dataclass
class _Checkout:
    since: float
    taken_by: str
    reported: bool = False


@dataclass(frozen=True)
class PoolStatus:
    """One pool's numbers at one moment."""

    name: str
    size: int
    capacity: int
    in_use: int
    idle: int
    longest_held_seconds: float


class PoolMonitor:
    """The pools of one ``DatabaseManager`` worker. ``also_report`` is called at
    each refresh, for the manager's other numbers."""

    def __init__(
        self,
        leak_after: Optional[float] = None,
        also_report: Optional[Callable[[], None]] = None,
    ) -> None:
        self.leak_after = leak_seconds() if leak_after is None else leak_after
        self._also_report = also_report
        self._engines: Dict[str, Any] = {}
        self._held: Dict[str, Dict[int, _Checkout]] = {}
        self._lock = threading.Lock()
        self._refreshed = time.monotonic()

    def watch(self, name: str, engine: Any) -> None:
        """Follow ``engine``'s pool (sync, or an async engine's) as ``name``."""
        sync_engine = getattr(engine, "sync_engine", engine)
        held: Dict[int, _Checkout] = {}
        with self._lock:
            self._engines[name] = sync_engine
            self._held[name] = held

        def _taken(dbapi_connection: Any, record: Any, proxy: Any) -> None:
            checkout = _Checkout(time.monotonic(), taken_by())
            with self._lock:
                held[id(record)] = checkout
            if checkout.since - self._refreshed >= REFRESH_SECONDS:
                self.refresh()

        def _returned(dbapi_connection: Any, record: Any) -> None:
            with self._lock:
                held.pop(id(record), None)

        event.listen(sync_engine.pool, "checkout", _taken)
        event.listen(sync_engine.pool, "checkin", _returned)
        # A detached connection has left the pool for good.
        event.listen(sync_engine.pool, "detach", _returned)

    def status(self) -> List[PoolStatus]:
        """Every watched pool that has a size (a queue pool) now."""
        now = time.monotonic()
        with self._lock:
            engines = dict(self._engines)
            oldest = {
                name: min((checkout.since for checkout in held.values()), default=now)
                for name, held in self._held.items()
            }
        found = []
        for name, engine in engines.items():
            pool = engine.pool
            if not hasattr(pool, "checkedout"):
                continue
            size = int(pool.size())
            found.append(
                PoolStatus(
                    name=name,
                    size=size,
                    capacity=size + max(0, int(getattr(pool, "_max_overflow", 0))),
                    in_use=int(pool.checkedout()),
                    idle=int(pool.checkedin()),
                    longest_held_seconds=now - oldest[name],
                )
            )
        return found

    def refresh(self) -> None:
        """Send the gauges and report leaks. Never raises: watching a pool must
        not fail the request that took a connection from it."""
        self._refreshed = time.monotonic()
        try:
            self._report_leaks()
            metrics = get_metrics_backend()
            for pool in self.status():
                labels = {"pool": pool.name}
                metrics.gauge("database_pool_size", pool.size, labels)
                metrics.gauge("database_pool_capacity", pool.capacity, labels)
                metrics.gauge("database_pool_in_use", pool.in_use, labels)
                metrics.gauge("database_pool_idle", pool.idle, labels)
                metrics.gauge(
                    "database_pool_longest_held_seconds",
                    pool.longest_held_seconds,
                    labels,
                )
            if self._also_report is not None:
                self._also_report()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not report the database's metrics: {exc}")

    def _report_leaks(self) -> None:
        if self.leak_after == 0:
            return
        now = time.monotonic()
        leaks = []
        with self._lock:
            for name, held in self._held.items():
                for checkout in held.values():
                    if checkout.reported or now - checkout.since < self.leak_after:
                        continue
                    checkout.reported = True
                    leaks.append((name, checkout))
        for name, checkout in leaks:
            logger.warning(
                f"Possible connection leak: a connection of the {name} database pool "
                f"has been out for {now - checkout.since:.0f} s, taken at "
                f"{checkout.taken_by} ({LEAK_SETTING}={self.leak_after:g})"
            )
            get_metrics_backend().counter(
                "database_pool_leaks_total", 1, {"pool": name}
            )


__all__ = [
    "LEAK_SETTING",
    "PoolMonitor",
    "PoolStatus",
    "REFRESH_SECONDS",
    "leak_seconds",
    "taken_by",
]

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Size each worker's connection pools to what the database server allows.

Every uvicorn worker holds two pools against the primary (sync and async), so
fixed per-pool sizes multiply: 20 + 30 overflow, times 2 engines, times 8
workers, is 800 connections against PostgreSQL's default ``max_connections``
of 100. The pools filled the server with idle connections and new ones were
refused (rpg-ai dev, 2026-12-04).

So the defaults come from the server: at boot the framework reads
``max_connections`` (less the superuser reserve), keeps a share of it for
this app (``DATABASE_POOL_SHARE``, default 0.8, leaving room for psql,
migrations and other clients), sets aside one connection per worker for its
setup engine, and splits the rest across ``UVICORN_WORKERS`` x 2 engines,
half held open and half overflow, capped at the old 20 + 30.

``DATABASE_POOL_SIZE`` / ``DATABASE_POOL_MAX_OVERFLOW`` still win when set;
the framework then only warns when they can exceed the server's limit.
``DATABASE_MAX_CONNECTIONS`` stands in for the server's value (a pooler in
front, a server the app may not query).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from zephyrex.lib.Logging import logger

ENGINES_PER_WORKER = 2  # sync + async against the primary
ASSUMED_MAX_CONNECTIONS = 100  # PostgreSQL's and MySQL's default
POOL_SIZE_CAP = 20
POOL_OVERFLOW_CAP = 30
SHARE_DEFAULT = 0.8


@dataclass(frozen=True)
class PoolPlan:
    pool_size: int
    max_overflow: int
    workers: int
    available: int
    explicit: bool

    @property
    def peak(self) -> int:
        """Connections the app can hold at most: every pool full, plus one
        setup connection per worker."""
        return self.workers * (
            ENGINES_PER_WORKER * (self.pool_size + self.max_overflow) + 1
        )


def _raw(name: str) -> str:
    from zephyrex.lib.Environment import env

    return (env(name) or "").strip()


def _int_env(name: str) -> Optional[int]:
    raw = _raw(name)
    return int(raw) if raw.isdigit() else None


def configured_workers() -> int:
    workers = _int_env("UVICORN_WORKERS")
    return workers if workers and workers > 0 else 1


def _share() -> float:
    raw = _raw("DATABASE_POOL_SHARE")
    try:
        share = float(raw) if raw else SHARE_DEFAULT
    except ValueError:
        return SHARE_DEFAULT
    return share if 0 < share <= 1 else SHARE_DEFAULT


def server_connection_limit(engine: Any, database_type: str) -> Optional[int]:
    """The connections the server lets ordinary clients open, or None when
    it cannot be read."""
    override = _int_env("DATABASE_MAX_CONNECTIONS")
    if override:
        return override
    try:
        with engine.connect() as connection:
            if database_type == "postgresql":
                limit = int(connection.exec_driver_sql("SHOW max_connections").scalar())
                reserved = int(
                    connection.exec_driver_sql(
                        "SHOW superuser_reserved_connections"
                    ).scalar()
                )
                return limit - reserved
            if database_type in ("mysql", "mariadb"):
                return int(
                    connection.exec_driver_sql("SELECT @@max_connections").scalar()
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Could not read the database's connection limit: {exc}")
    return None


def plan_pools(available: Optional[int], workers: int) -> PoolPlan:
    """Pool sizes for ``workers`` workers sharing ``available`` connections."""
    known = available if available and available > 0 else ASSUMED_MAX_CONNECTIONS
    size = _int_env("DATABASE_POOL_SIZE")
    overflow = _int_env("DATABASE_POOL_MAX_OVERFLOW")
    if size is not None or overflow is not None:
        return PoolPlan(
            pool_size=size if size is not None else POOL_SIZE_CAP,
            max_overflow=overflow if overflow is not None else POOL_OVERFLOW_CAP,
            workers=workers,
            available=known,
            explicit=True,
        )
    budget = int(known * _share()) - workers  # one setup connection each
    per_engine = max(2, budget // (workers * ENGINES_PER_WORKER))
    held = max(1, per_engine // 2)
    return PoolPlan(
        pool_size=min(held, POOL_SIZE_CAP),
        max_overflow=min(per_engine - held, POOL_OVERFLOW_CAP),
        workers=workers,
        available=known,
        explicit=False,
    )


def size_pools(engine: Any, database_type: str) -> PoolPlan:
    """Read the server's limit through ``engine`` and plan the pools; logs the
    plan, and warns when it can exceed the limit."""
    available = server_connection_limit(engine, database_type)
    plan = plan_pools(available, configured_workers())
    logger.info(
        f"Database pools: {plan.pool_size} + {plan.max_overflow} overflow per engine, "
        f"{plan.workers} worker(s), up to {plan.peak} of {plan.available} connections"
        + (" (DATABASE_POOL_SIZE/MAX_OVERFLOW)" if plan.explicit else "")
    )
    if plan.peak > plan.available:
        logger.warning(
            f"Database pools can open {plan.peak} connections, more than the "
            f"{plan.available} the server allows: new connections will be refused "
            "under load. Unset DATABASE_POOL_SIZE/DATABASE_POOL_MAX_OVERFLOW to "
            "size them from the server, or lower them."
        )
    return plan

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep a worker's busiest connections warm.

A PostgreSQL connection is slow the first time it runs a query: the backend
loads the catalog entries the query touches, so an indexed join that plans
in 0.37 ms on a warm connection took 8 ms on a cold one (Zephyrex RPG, dev,
2026-12-25). psycopg also prepares a statement only after it has run
``prepare_threshold`` times (default 5) on the same connection, and a
prepared statement skips planning once PostgreSQL settles on its generic
plan (0.02-0.04 ms).

SQLAlchemy's pool hands out the connection that has waited longest (FIFO),
so a worker with many open connections spreads its requests over all of
them, and each stays cold and seldom reaches its prepare threshold. Taking
the most recently returned one (LIFO) keeps a few connections doing the
work; the rest sit idle until load needs them, and the idle-connection ping
(``PoolPing``) checks them before reuse.

- ``DATABASE_POOL_LIFO`` (default true): LIFO checkout for every server
  database pool, sync and async, primary and replicas. "false" restores
  FIFO.
- ``DATABASE_PREPARE_THRESHOLD`` (default unset: psycopg's 5): executions
  of a statement on one connection before psycopg prepares it; 0 prepares
  every statement at once. "none" never prepares, for a pooler that cannot
  hold prepared statements across its server connections (pgbouncer before
  1.21, or 1.21+ in transaction mode without ``max_prepared_statements``).
  It applies to the sync psycopg engines only: asyncpg keeps its own
  statement cache.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from zephyrex.lib.Environment import env, env_bool

LIFO_SETTING = "DATABASE_POOL_LIFO"
PREPARE_SETTING = "DATABASE_PREPARE_THRESHOLD"

#: Distinguishes "not configured" from "never prepare" (None).
_DEFAULT = object()


def prepare_threshold() -> Any:
    """The configured threshold: an int, None (never prepare), or _DEFAULT."""
    raw = (env(PREPARE_SETTING) or "").strip().lower()
    if not raw:
        return _DEFAULT
    if raw == "none":
        return None
    value = int(raw)
    if value < 0:
        raise ValueError(f"{PREPARE_SETTING} must be 0 or more, or 'none'")
    return value


def apply_reuse_policy(
    configs: Tuple[Dict[str, Any], ...],
    database_type: str,
    sync_config: Optional[Dict[str, Any]] = None,
) -> None:
    """Set LIFO checkout on every pool in ``configs`` and the prepare
    threshold on ``sync_config`` (the psycopg engine), for a server
    database. SQLite keeps its pools as they are."""
    if database_type == "sqlite":
        return
    lifo = env_bool(LIFO_SETTING, True)
    for config in configs:
        config["pool_use_lifo"] = lifo
    threshold = prepare_threshold()
    if (
        sync_config is not None
        and database_type == "postgresql"
        and threshold is not _DEFAULT
    ):
        connect_args = dict(sync_config.get("connect_args") or {})
        connect_args["prepare_threshold"] = threshold
        sync_config["connect_args"] = connect_args


__all__ = ["LIFO_SETTING", "PREPARE_SETTING", "apply_reuse_policy", "prepare_threshold"]

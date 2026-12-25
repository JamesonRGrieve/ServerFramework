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
- ``DATABASE_JIT`` (default "off"): PostgreSQL's JIT for the framework's
  own connections, sync and async. A query whose plan cost passes
  ``jit_above_cost`` (100000 by default) is compiled before it runs, and
  compiling costs 45-105 ms a statement where the reads themselves take
  0.1-55 ms (Latency_bench_test on PostgreSQL 17, 10000 rows a table,
  2026-12-25: no framework read reached that cost; the highest was 5945,
  so a statement crosses it only on far bigger tables or a misestimate,
  and then loses). "on" turns it on; "server" leaves the server's setting.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from zephyrex.lib.Environment import env, env_bool

LIFO_SETTING = "DATABASE_POOL_LIFO"
PREPARE_SETTING = "DATABASE_PREPARE_THRESHOLD"
JIT_SETTING = "DATABASE_JIT"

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


def jit_setting() -> Optional[str]:
    """ "on" or "off" for the framework's connections, or None to leave the
    server's own setting."""
    raw = (env(JIT_SETTING) or "off").strip().lower()
    if raw == "server":
        return None
    if raw not in ("on", "off"):
        raise ValueError(f"{JIT_SETTING} must be 'off', 'on' or 'server'")
    return raw


def _set_jit(
    sync_config: Optional[Dict[str, Any]],
    async_config: Optional[Dict[str, Any]],
    value: str,
) -> None:
    if sync_config is not None:
        # libpq's startup options; added to any the deployment already set.
        connect_args = dict(sync_config.get("connect_args") or {})
        options = str(connect_args.get("options") or "").strip()
        connect_args["options"] = f"{options} -c jit={value}".strip()
        sync_config["connect_args"] = connect_args
    if async_config is not None:
        connect_args = dict(async_config.get("connect_args") or {})
        server_settings = dict(connect_args.get("server_settings") or {})
        server_settings["jit"] = value
        connect_args["server_settings"] = server_settings
        async_config["connect_args"] = connect_args


def apply_reuse_policy(
    configs: Tuple[Dict[str, Any], ...],
    database_type: str,
    sync_config: Optional[Dict[str, Any]] = None,
    async_config: Optional[Dict[str, Any]] = None,
) -> None:
    """Set LIFO checkout on every pool in ``configs``, the prepare
    threshold on ``sync_config`` (the psycopg engine), and the JIT setting
    on ``sync_config`` and ``async_config`` (asyncpg), for a server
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
    jit = jit_setting()
    if database_type == "postgresql" and jit is not None:
        _set_jit(sync_config, async_config, jit)


__all__ = [
    "JIT_SETTING",
    "LIFO_SETTING",
    "PREPARE_SETTING",
    "apply_reuse_policy",
    "jit_setting",
    "prepare_threshold",
]

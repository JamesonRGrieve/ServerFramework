# SPDX-License-Identifier: AGPL-3.0-or-later
"""Ping a pooled connection before reuse only when it sat idle a while.

``pool_pre_ping`` pings on every checkout, and every manager call checks a
connection out (``with_session`` opens a session per call), so on
PostgreSQL each call paid a ``SELECT 1`` round trip on top of its BEGIN,
its query and its COMMIT or ROLLBACK. A connection that went back to the
pool moments ago is almost never dead; one that sat idle may have been
dropped by the server, a restart or a firewall.

So a connection is pinged on checkout only when it was idle at least
``DATABASE_POOL_PING_IDLE_SECONDS`` (default 30); a dead one found that way
is replaced before the caller sees it, as ``pool_pre_ping`` would. ``0``
pings on every checkout (``pool_pre_ping`` itself). A connection used
without a ping that turns out dead (the server went away within the idle
window) fails its statement as it would with no ping, is discarded, and
logs a warning naming this setting.
"""

from __future__ import annotations

import time
from typing import Any, Dict

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError

from zephyrex.lib.Logging import logger

PING_IDLE_SECONDS_DEFAULT = 30.0
PING_IDLE_SETTING = "DATABASE_POOL_PING_IDLE_SECONDS"

# Keys in a pooled connection's ``info``.
_IDLE_SINCE = "zephyrex_idle_since"
_UNPINGED = "zephyrex_unpinged"


def ping_idle_seconds() -> float:
    """``DATABASE_POOL_PING_IDLE_SECONDS``: how long a connection may sit idle
    and still be reused without a ping (0: always ping)."""
    from zephyrex.lib.Environment import env

    raw = (env(PING_IDLE_SETTING) or "").strip()
    if not raw:
        return PING_IDLE_SECONDS_DEFAULT
    try:
        seconds = float(raw)
    except ValueError:
        logger.warning(
            "%s=%r is not a number; using %s",
            PING_IDLE_SETTING,
            raw,
            PING_IDLE_SECONDS_DEFAULT,
        )
        return PING_IDLE_SECONDS_DEFAULT
    return seconds if seconds >= 0 else PING_IDLE_SECONDS_DEFAULT


def apply_ping_policy(engine_config: Dict[str, Any], idle_seconds: float) -> None:
    """Set ``pool_pre_ping`` in an engine's configuration: on only when every
    checkout is pinged (``idle_seconds`` 0); otherwise ``ping_idle_connections``
    pings the idle ones."""
    engine_config["pool_pre_ping"] = idle_seconds == 0


def ping_idle_connections(engine: Any, idle_seconds: float) -> None:
    """Ping a connection of ``engine``'s pool (sync, or an async engine's) at
    checkout when it sat idle ``idle_seconds`` or longer; a no-op at 0, when
    ``pool_pre_ping`` does it."""
    if idle_seconds == 0:
        return
    sync_engine = getattr(engine, "sync_engine", engine)
    dialect = sync_engine.dialect

    @event.listens_for(sync_engine.pool, "checkin")
    def _went_idle(dbapi_connection: Any, record: Any) -> None:
        if record is not None:
            record.info[_IDLE_SINCE] = time.monotonic()

    @event.listens_for(sync_engine.pool, "checkout")
    def _ping_if_idle(dbapi_connection: Any, record: Any, proxy: Any) -> None:
        idle_since = record.info.pop(_IDLE_SINCE, None)
        if idle_since is None:  # just connected
            record.info[_UNPINGED] = False
            return
        if time.monotonic() - idle_since < idle_seconds:
            record.info[_UNPINGED] = True
            return
        record.info[_UNPINGED] = False
        try:
            dialect.do_ping(dbapi_connection)
        except Exception as exc:  # noqa: BLE001
            # The pool discards it and checks out another.
            raise DisconnectionError(
                f"pooled connection failed its ping: {exc}"
            ) from exc

    @event.listens_for(sync_engine, "handle_error")
    def _dead_without_ping(context: Any) -> None:
        connection = context.connection
        if not context.is_disconnect or connection is None:
            return
        try:
            unpinged = connection.info.get(_UNPINGED, False)
        except Exception:  # noqa: BLE001
            return
        if unpinged:
            logger.warning(
                "A pooled database connection reused without a ping was dead (the server "
                "restarted or dropped it within %s s of its last use); the statement failed "
                "and the connection is discarded. Lower %s, or set it to 0 to ping on every "
                "checkout.",
                idle_seconds,
                PING_IDLE_SETTING,
            )

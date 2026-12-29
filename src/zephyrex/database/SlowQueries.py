# SPDX-License-Identifier: AGPL-3.0-or-later
"""Report a worker's slow statements and waits for a connection. Off unless
``DATABASE_SLOW_QUERY_SECONDS`` is above 0.

On, every engine ``PoolMonitor`` watches sends the metrics backend
(``lib.Metrics``), labelled ``pool``:

- ``database_query_seconds``: how long each statement took (histogram);
- ``database_connection_wait_seconds``: how long each checkout waited for a
  connection, opening one included (histogram; server databases only);
- ``database_slow_queries_total``: statements at or over the setting;
- ``database_slow_connection_waits_total``: waits at or over it.

A slow statement is also logged with the code that ran it, once a minute at
most for the same statement, with how often it was slow in between. Its bound
values are never logged: they hold what users wrote. A statement that failed
(a timeout, a lock) counts like any other.

A statement's time ends when the database answers; reading many rows
afterwards isn't in it.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import event
from sqlalchemy.pool import AsyncAdaptedQueuePool, QueuePool

from zephyrex.database.PoolMonitor import taken_by
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.lib.Metrics import get_metrics_backend

SETTING = "DATABASE_SLOW_QUERY_SECONDS"
REPEAT_SECONDS = 60.0
MAX_STATEMENT = 500
# Different statements remembered as logged; past it, all are forgotten.
MAX_REMEMBERED = 500

_WAITED = "zephyrex_waited"
_STARTED = "_zephyrex_started"


def slow_query_seconds() -> float:
    """``DATABASE_SLOW_QUERY_SECONDS``; 0 (the default) is off."""
    raw = (env(SETTING) or "").strip()
    try:
        seconds = float(raw or 0)
    except ValueError:
        seconds = -1.0
    if not 0 <= seconds < float("inf"):
        raise ValueError(f"{SETTING} must be a number of seconds, 0 or more")
    return seconds


class _TimedCheckout(QueuePool):
    """Leaves on each connection's record how long its checkout waited, for
    the ``checkout`` event: SQLAlchemy has no event before the wait."""

    def _do_get(self) -> Any:
        started = time.monotonic()
        record: Any = super()._do_get()
        # The pool may call itself again; the outermost call writes last.
        record.record_info[_WAITED] = time.monotonic() - started
        return record


class TimedQueuePool(_TimedCheckout):
    pass


class TimedAsyncQueuePool(_TimedCheckout, AsyncAdaptedQueuePool):
    pass


def time_checkouts(sync_config: Dict[str, Any], async_config: Dict[str, Any]) -> None:
    """Build these engines' pools so that waits are measured, if reporting is
    on. A config that names its own pool class keeps it, unmeasured."""
    if slow_query_seconds() > 0:
        sync_config.setdefault("poolclass", TimedQueuePool)
        async_config.setdefault("poolclass", TimedAsyncQueuePool)


class SlowQueries:
    """The slow statements of one ``DatabaseManager`` worker."""

    def __init__(self, slow_after: Optional[float] = None) -> None:
        self.slow_after = slow_query_seconds() if slow_after is None else slow_after
        self._lock = threading.Lock()
        # Statement -> when it was last logged, and how often slow since.
        self._logged: Dict[str, Tuple[float, int]] = {}

    def watch(self, name: str, engine: Any) -> None:
        """Time ``engine``'s statements (sync, or an async engine's) as
        ``name``. Call it before the engine is copied with
        ``execution_options``: a copy keeps the events it was made with."""
        if self.slow_after <= 0:
            return
        sync_engine = getattr(engine, "sync_engine", engine)

        def _before(
            conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: Any
        ) -> None:
            if context is not None:
                setattr(context, _STARTED, time.monotonic())

        def _after(
            conn: Any, cursor: Any, statement: str, params: Any, context: Any, many: Any
        ) -> None:
            self._ran(name, statement, context)

        def _failed(failure: Any) -> None:
            self._ran(name, failure.statement or "", failure.execution_context)

        def _checked_out(dbapi_connection: Any, record: Any, proxy: Any) -> None:
            waited = record.record_info.pop(_WAITED, None)
            if waited is not None:
                self._waited(name, waited)

        event.listen(sync_engine, "before_cursor_execute", _before)
        event.listen(sync_engine, "after_cursor_execute", _after)
        event.listen(sync_engine, "handle_error", _failed)
        event.listen(sync_engine.pool, "checkout", _checked_out)

    def _ran(self, name: str, statement: str, context: Any) -> None:
        """Never raises: reporting must not fail the query it reports."""
        started = getattr(context, _STARTED, None)
        if started is None:
            return
        try:
            # Once per statement: reading its result can still fail.
            setattr(context, _STARTED, None)
            seconds = time.monotonic() - started
            metrics, labels = get_metrics_backend(), {"pool": name}
            metrics.histogram("database_query_seconds", seconds, labels)
            if seconds >= self.slow_after:
                metrics.counter("database_slow_queries_total", 1, labels)
                self._log(name, statement, seconds)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not report a statement's time: {exc}")

    def _waited(self, name: str, seconds: float) -> None:
        try:
            metrics, labels = get_metrics_backend(), {"pool": name}
            metrics.histogram("database_connection_wait_seconds", seconds, labels)
            if seconds >= self.slow_after:
                metrics.counter("database_slow_connection_waits_total", 1, labels)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Could not report a wait for a connection: {exc}")

    def _log(self, name: str, statement: str, seconds: float) -> None:
        now = time.monotonic()
        with self._lock:
            logged = self._logged.get(statement)
            if logged is not None and now - logged[0] < REPEAT_SECONDS:
                self._logged[statement] = (logged[0], logged[1] + 1)
                return
            if logged is None and len(self._logged) >= MAX_REMEMBERED:
                self._logged.clear()
            self._logged[statement] = (now, 0)
        between = logged[1] if logged else 0
        again = f", and {between} more since it was last logged" if between else ""
        text = " ".join(statement.split())
        if len(text) > MAX_STATEMENT:
            text = f"{text[:MAX_STATEMENT]}..."
        logger.warning(
            f"Slow query on the {name} database pool: {seconds:.3f} s, run at "
            f"{taken_by()}{again} ({SETTING}={self.slow_after:g}): {text}"
        )


__all__ = [
    "SETTING",
    "SlowQueries",
    "TimedAsyncQueuePool",
    "TimedQueuePool",
    "slow_query_seconds",
    "time_checkouts",
]

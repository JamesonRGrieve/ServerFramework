# SPDX-License-Identifier: AGPL-3.0-or-later
"""Plain reads without a transaction on PostgreSQL (psycopg 3).

Every manager holds its own session, and a psycopg connection outside
autocommit opens a transaction before its first statement: a lone SELECT
cost a BEGIN, the SELECT and a ROLLBACK when the session closed, three round
trips. On rpg's dev CT the BEGIN and ROLLBACK were about half of a small GET
(profile of 2026-12-24).

The database manager's own session factories bind to the engine in
AUTOCOMMIT, and a transaction is begun lazily: before the first statement
that is not a plain read, ``BEGIN`` is sent on the connection. psycopg's
``commit()`` and ``rollback()`` act on the server's transaction state, not on
the autocommit flag, so SQLAlchemy's usual commit and rollback end that
transaction, and with none open they send nothing.

- **Runs without BEGIN:** a compiled ``SELECT`` that neither locks rows
  (``FOR UPDATE``/``SHARE``) nor streams (a server-side cursor), and calls no
  transaction-scoped function (``pg_advisory_xact_*``, ``set_config``).
- **Begins first:** everything else. Every flush (INSERT, UPDATE, DELETE),
  every ``text()`` or driver-level statement (an advisory lock, a
  ``SAVEPOINT``, tenant ``set_config(..., true)``), a ``WITH`` query (it may
  hold a data-modifying CTE), a locking or streamed SELECT. Once begun, the
  session's later statements run in that transaction until it commits or
  rolls back, as before.

Why reads lose nothing: under READ COMMITTED, PostgreSQL's default and the
only level the framework uses, every statement of a transaction takes its own
snapshot, so reads grouped in a transaction saw nothing more consistent than
separate statements do. An engine configured with another isolation level
keeps its transactions. Rows committed by another worker are visible to the
next read either way.

What is unchanged: a unit of work's connection (one transaction by design,
from the plain engine), the async engine (asyncpg), SQLite (its own explicit
BEGIN handling), psycopg2 (its ``commit()`` sends nothing in autocommit, so a
manual BEGIN would never commit). ``DATABASE_LAZY_BEGIN=false`` turns it off.

Nothing is held across a request: a session's connection goes back to the
pool when the session closes, and a session that only read leaves it idle,
not idle in transaction.
"""

import re
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.sql.selectable import CompoundSelect, Select

from zephyrex.lib.Environment import env_bool

OPTION = "zephyrex_lazy_begin"
SETTING = "DATABASE_LAZY_BEGIN"

_READ_COMMITTED = (None, "READ COMMITTED", "READ_COMMITTED")

# A SELECT whose effect lasts to the end of its transaction: in autocommit
# the lock or setting would end with the statement.
_NEEDS_TRANSACTION = re.compile(
    r"pg_advisory_xact|set_config\s*\("
    r"|\bFOR\s+(?:UPDATE|SHARE|NO\s+KEY\s+UPDATE|KEY\s+SHARE)\b",
    re.IGNORECASE,
)


def supported(engine: Engine) -> bool:
    """psycopg 3 on PostgreSQL at READ COMMITTED (or the server default)."""
    if engine.dialect.name != "postgresql" or engine.dialect.driver != "psycopg":
        return False
    # create_engine(isolation_level=...) lands on the dialect (SQLAlchemy
    # 2.x keeps it as _on_connect_isolation_level); an execution option on
    # the engine overrides it.
    level = (
        engine.get_execution_options().get("isolation_level")
        or getattr(engine.dialect, "_on_connect_isolation_level", None)
        or getattr(engine.dialect, "isolation_level", None)
    )
    if isinstance(level, str):
        level = level.upper()
    return level in _READ_COMMITTED


def lazy_begin_engine(engine: Engine) -> Engine:
    """``engine`` in AUTOCOMMIT with the lazy BEGIN, sharing its pool; the
    engine itself where it does not apply or the setting turns it off."""
    if not env_bool(SETTING, True) or not supported(engine):
        return engine
    if not event.contains(engine, "before_cursor_execute", _begin_unless_plain_read):
        event.listen(engine, "before_cursor_execute", _begin_unless_plain_read)
    return engine.execution_options(isolation_level="AUTOCOMMIT", **{OPTION: True})


def plain_read(statement: str, context: Any) -> bool:
    """Whether ``statement`` can run outside a transaction (module doc)."""
    compiled = getattr(context, "compiled", None)
    if compiled is None:
        return False
    construct = getattr(compiled, "statement", None)
    if not isinstance(construct, (Select, CompoundSelect)):
        return False
    if getattr(construct, "_for_update_arg", None) is not None:
        return False
    options = getattr(context, "execution_options", None) or {}
    if options.get("stream_results") or options.get("yield_per"):
        return False
    if statement.lstrip()[:6].upper() != "SELECT":
        return False
    return _NEEDS_TRANSACTION.search(statement) is None


def _begin_unless_plain_read(
    conn: Any,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: Any,
    executemany: bool,
) -> None:
    if not conn.get_execution_options().get(OPTION):
        return
    raw = conn.connection.dbapi_connection
    if raw is None or not raw.autocommit:
        return  # a caller set another isolation level on this connection
    # psycopg's TransactionStatus, read by name: core does not install
    # psycopg (the postgresql extra does), so this module never imports it.
    if raw.info.transaction_status.name != "IDLE":
        return  # already begun
    if not executemany and plain_read(statement, context):
        return
    raw.execute("BEGIN")


__all__ = ["OPTION", "SETTING", "lazy_begin_engine", "plain_read", "supported"]

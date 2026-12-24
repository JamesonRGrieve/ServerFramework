# SPDX-License-Identifier: AGPL-3.0-or-later
"""Index changes a migration can make on a live, large table.

``create_index`` and ``drop_index`` here differ from alembic's in three ways:

- **No write lock on PostgreSQL.** They run ``CONCURRENTLY``, outside the
  migration's transaction (an ``autocommit_block``): a plain
  ``CREATE INDEX`` blocks every write to the table while it builds, which on
  a table of millions of rows is minutes of refused writes.
- **Partial everywhere it exists.** ``where`` becomes the index predicate on
  PostgreSQL, SQLite and SQL Server. MySQL and MariaDB have no partial
  indexes: there the index covers every row, which is larger but correct.
- **Idempotent.** A table that is missing, an index already there (made by
  ``create_all`` from the current model) or already gone is left alone, so
  a database built either way migrates cleanly. An index an interrupted
  concurrent build left invalid on PostgreSQL (maintained on every write,
  never read) is not "there": it is dropped and built again.

The model declares the same index as a ``TableIndex`` (same name, columns and
``where``) so the migrated schema and the model never drift.
"""

from typing import Any, Dict, Optional, Sequence

import sqlalchemy as sa
from alembic import op


def _inspector() -> sa.engine.reflection.Inspector:
    return sa.inspect(op.get_bind())


def has_index(table: str, name: str) -> bool:
    inspector = _inspector()
    if not inspector.has_table(table):
        return False
    return any(index["name"] == name for index in inspector.get_indexes(table))


def _dialect() -> str:
    return op.get_bind().dialect.name


def _is_invalid(name: str) -> bool:
    """Whether the index ``name`` is one an interrupted ``CONCURRENTLY``
    build left invalid (PostgreSQL; no other database leaves one)."""
    if _dialect() != "postgresql":
        return False
    rows = op.get_bind().execute(
        sa.text(
            "SELECT NOT i.indisvalid FROM pg_index i"
            " JOIN pg_class c ON c.oid = i.indexrelid"
            " JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE c.relname = :name AND n.nspname = current_schema()"
        ),
        {"name": name},
    )
    return bool(rows.scalar())


def create_index(
    name: str,
    table: str,
    columns: Sequence[str],
    where: Optional[str] = None,
) -> None:
    """Create ``name`` on ``table`` unless it is there (or the table is not);
    one left invalid is dropped and built again."""
    if not _inspector().has_table(table):
        return
    if has_index(table, name):
        if not _is_invalid(name):
            return
        drop_index(name, table)
    options: Dict[str, Any] = {}
    if where is not None:
        options = {
            "postgresql_where": sa.text(where),
            "sqlite_where": sa.text(where),
            "mssql_where": sa.text(where),
        }
    if _dialect() == "postgresql":
        with op.get_context().autocommit_block():
            op.create_index(
                name, table, list(columns), postgresql_concurrently=True, **options
            )
    else:
        op.create_index(name, table, list(columns), **options)


def drop_index(name: str, table: str) -> None:
    """Drop ``name`` from ``table`` if it is there."""
    if not has_index(table, name):
        return
    if _dialect() == "postgresql":
        with op.get_context().autocommit_block():
            op.drop_index(name, table_name=table, postgresql_concurrently=True)
    else:
        op.drop_index(name, table_name=table)

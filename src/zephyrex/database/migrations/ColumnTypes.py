# SPDX-License-Identifier: AGPL-3.0-or-later
"""Column type changes a migration makes on a database built either way.

A table an extension's migration created has the types the migration
named; a table built from the model (``create_all``) has the types the
model builder gave it. Until the builder mapped ``date`` to ``Date``, a
model-built date column was a VARCHAR holding ISO text, while a migrated one
was a DATE. ``ensure_date`` brings either to DATE, and leaves one that
already is alone. Likewise ``ensure_integer`` for an IntEnum field, which
the builder made a String before it mapped int subclasses to Integer.

A value that is not a date fails the migration (PostgreSQL's ``::date``,
MySQL's strict conversion) rather than being lost. SQLite stores a date as
its text either way, so there is nothing to change there.
"""

from typing import Any

import sqlalchemy as sa
from alembic import op


def _ensure(table: str, column: str, target: Any, cast: str, already: Any) -> None:
    """Make ``table.column`` a ``target`` where ``already(type)`` is false."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(table):
        return
    found = next((c for c in inspector.get_columns(table) if c["name"] == column), None)
    if found is None or already(found["type"]):
        return
    dialect = bind.dialect.name
    if dialect == "postgresql":
        op.execute(
            f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
            f'TYPE {cast} USING "{column}"::{cast.lower()}'
        )
    elif dialect in ("mysql", "mariadb"):
        op.alter_column(
            table,
            column,
            existing_type=found["type"],
            type_=target,
            existing_nullable=found["nullable"],
        )


def ensure_date(table: str, column: str) -> None:
    """Make ``table.column`` a DATE where it is not one yet."""
    _ensure(
        table,
        column,
        sa.Date(),
        "DATE",
        lambda kind: isinstance(kind, sa.Date) and not isinstance(kind, sa.DateTime),
    )


def ensure_integer(table: str, column: str) -> None:
    """Make ``table.column`` an INTEGER where it is not an integer yet (an
    IntEnum field the builder made a String before it mapped int subclasses
    to Integer)."""
    _ensure(
        table,
        column,
        sa.Integer(),
        "INTEGER",
        lambda kind: isinstance(kind, sa.Integer),
    )

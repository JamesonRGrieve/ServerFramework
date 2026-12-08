# SPDX-License-Identifier: AGPL-3.0-or-later
"""Column type changes a migration makes on a database built either way.

A table an extension's migration created has the types the migration
named; a table built from the model (``create_all``) has the types the
model builder gave it. Until the builder mapped ``date`` to ``Date``, a
model-built date column was a VARCHAR holding ISO text, while a migrated one
was a DATE. ``ensure_date`` brings either to DATE, and leaves one that
already is alone.

A value that is not a date fails the migration (PostgreSQL's ``::date``,
MySQL's strict conversion) rather than being lost. SQLite stores a date as
its text either way, so there is nothing to change there.
"""

import sqlalchemy as sa
from alembic import op


def ensure_date(table: str, column: str) -> None:
    """Make ``table.column`` a DATE where it is not one yet."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if not inspector.has_table(table):
        return
    found = next((c for c in inspector.get_columns(table) if c["name"] == column), None)
    if found is None:
        return
    current = found["type"]
    if isinstance(current, sa.Date) and not isinstance(current, sa.DateTime):
        return
    dialect = bind.dialect.name
    if dialect == "postgresql":
        op.execute(
            f'ALTER TABLE "{table}" ALTER COLUMN "{column}" '
            f'TYPE DATE USING "{column}"::date'
        )
    elif dialect in ("mysql", "mariadb"):
        op.alter_column(
            table,
            column,
            existing_type=current,
            type_=sa.Date(),
            existing_nullable=found["nullable"],
        )

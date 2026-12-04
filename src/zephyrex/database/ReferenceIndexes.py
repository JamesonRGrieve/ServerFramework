# SPDX-License-Identifier: AGPL-3.0-or-later
"""Give an existing database the reference-column indexes its models declare.

Every ``<name>_id`` reference column is indexed in the model (each
``list(<name>_id=...)`` and get-by-reference reads it); a database migrated
before that holds the columns without the indexes, so every such read scans
the table. At boot, after migrations, :func:`ensure_reference_indexes` adds
each one-column index on a foreign-key column that the database lacks:

- a column already leading some index (a hand-made one, a unique constraint,
  a composite) counts as indexed, and nothing is added;
- on PostgreSQL the index is built ``CONCURRENTLY``, so writes to the table go
  on while it builds, and ``IF NOT EXISTS`` lets workers booting together race
  safely; a failure is logged and boot carries on (the table only stays slow).

``DB_ENSURE_REFERENCE_INDEXES=false`` turns the step off.
"""

from __future__ import annotations

from typing import Any, List, Set

from sqlalchemy import inspect
from sqlalchemy.schema import CreateIndex, Index, MetaData

from zephyrex.lib.Logging import logger


def _reference_indexes(metadata: MetaData, table_names: Set[str]) -> List[Index]:
    found = []
    for table in metadata.sorted_tables:
        if table.name not in table_names:
            continue
        for index in table.indexes:
            columns = list(index.columns)
            if len(columns) == 1 and columns[0].foreign_keys and not index.unique:
                found.append(index)
    return found


def _leading_columns(inspector: Any, table_name: str) -> Set[str]:
    """The columns that already lead an index on the table."""
    leading: Set[str] = set()
    for index in inspector.get_indexes(table_name):
        names = index.get("column_names") or []
        if names and names[0]:
            leading.add(names[0])
    for constraint in inspector.get_unique_constraints(table_name):
        names = constraint.get("column_names") or []
        if names:
            leading.add(names[0])
    primary = inspector.get_pk_constraint(table_name).get("constrained_columns") or []
    if primary:
        leading.add(primary[0])
    return leading


def missing_reference_indexes(engine: Any, metadata: MetaData) -> List[Index]:
    """The reference indexes the models declare and the database lacks."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing = []
    covered: dict[str, Set[str]] = {}
    for index in _reference_indexes(metadata, tables):
        table_name = index.table.name  # type: ignore[union-attr]
        if table_name not in covered:
            covered[table_name] = _leading_columns(inspector, table_name)
        column = list(index.columns)[0].name
        if column not in covered[table_name]:
            missing.append(index)
    return missing


def _create_sql(index: Index, dialect: Any) -> str:
    sql = str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect))
    if dialect.name == "postgresql":
        sql = sql.replace("CREATE INDEX ", "CREATE INDEX CONCURRENTLY ", 1)
    return sql


def ensure_reference_indexes(engine: Any, metadata: MetaData) -> List[str]:
    """Create the missing reference indexes; the names of those created."""
    from zephyrex.lib.Environment import env_bool

    if not env_bool("DB_ENSURE_REFERENCE_INDEXES", default=True):
        return []
    try:
        missing = missing_reference_indexes(engine, metadata)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Reference index check skipped: {exc}")
        return []
    created = []
    for index in missing:
        sql = _create_sql(index, engine.dialect)
        try:
            # CONCURRENTLY cannot run inside a transaction block.
            with engine.connect().execution_options(
                isolation_level="AUTOCOMMIT"
            ) as connection:
                connection.exec_driver_sql(sql)
            created.append(str(index.name))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Reference index {index.name} not created: {exc}")
    if created:
        logger.info(
            f"Created {len(created)} missing reference index(es): {', '.join(created)}"
        )
    return created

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
  on while it builds; a failure is logged and boot carries on (the table only
  stays slow);
- an interrupted concurrent build (a restart, a cancelled wait) leaves an
  invalid index (``pg_index.indisvalid`` false) that PostgreSQL maintains on
  every write and never reads. It covers nothing: a declared index left
  invalid, and a ``REINDEX CONCURRENTLY`` leftover of one (``<name>_ccnew``,
  ``<name>_ccold``), is dropped and the index built again. Found on RPG's dev
  database: 35 such indexes, 2026-12-24;
- on PostgreSQL one worker does the step, under an advisory lock; a worker
  booting alongside skips it, so no worker mistakes another's build in
  progress for a broken one, or builds the same index twice.

``DB_ENSURE_REFERENCE_INDEXES=false`` turns the step off.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Set

from sqlalchemy import inspect, text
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


# pg_try_advisory_lock key of the step: one worker at a time ensures.
_LOCK_KEY = 0x7A78_5246_4958  # "zxRFIX"

# What REINDEX CONCURRENTLY names its interim copies of ``<name>``.
_REINDEX_LEFTOVER = re.compile(r"^(?P<name>.+)_cc(new|old)[0-9]*$")


def invalid_indexes(engine: Any) -> Dict[str, Set[str]]:
    """Per table, the invalid indexes of the current schema (PostgreSQL; no
    other database leaves one)."""
    if engine.dialect.name != "postgresql":
        return {}
    found: Dict[str, Set[str]] = {}
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT t.relname, c.relname FROM pg_index i"
                " JOIN pg_class c ON c.oid = i.indexrelid"
                " JOIN pg_class t ON t.oid = i.indrelid"
                " JOIN pg_namespace n ON n.oid = t.relnamespace"
                " WHERE NOT i.indisvalid AND n.nspname = current_schema()"
            )
        )
        for table_name, index_name in rows:
            found.setdefault(str(table_name), set()).add(str(index_name))
    return found


def _leading_columns(
    inspector: Any, table_name: str, invalid: Optional[Set[str]] = None
) -> Set[str]:
    """The columns that already lead a valid index on the table."""
    leading: Set[str] = set()
    for index in inspector.get_indexes(table_name):
        if index.get("name") in (invalid or set()):
            continue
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


def missing_reference_indexes(
    engine: Any, metadata: MetaData, invalid: Optional[Dict[str, Set[str]]] = None
) -> List[Index]:
    """The reference indexes the models declare and the database lacks (an
    invalid index counts as lacking)."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if invalid is None:
        invalid = invalid_indexes(engine)
    missing = []
    covered: dict[str, Set[str]] = {}
    for index in _reference_indexes(metadata, tables):
        table_name = index.table.name  # type: ignore[union-attr]
        if table_name not in covered:
            covered[table_name] = _leading_columns(
                inspector, table_name, invalid.get(table_name)
            )
        column = list(index.columns)[0].name
        if column not in covered[table_name]:
            missing.append(index)
    return missing


def _create_sql(index: Index, dialect: Any) -> str:
    sql = str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect))
    if dialect.name == "postgresql":
        sql = sql.replace("CREATE INDEX ", "CREATE INDEX CONCURRENTLY ", 1)
    return sql


def _drop_sql(name: str, dialect: Any) -> str:
    quoted = dialect.identifier_preparer.quote(name)
    if dialect.name == "postgresql":
        return f"DROP INDEX CONCURRENTLY IF EXISTS {quoted}"
    return f"DROP INDEX IF EXISTS {quoted}"


def _broken(metadata: MetaData, invalid: Dict[str, Set[str]]) -> List[tuple[str, str]]:
    """(table, index) of each invalid index that is a declared reference
    index, or a REINDEX CONCURRENTLY leftover of one."""
    declared = {str(index.name) for index in _reference_indexes(metadata, set(invalid))}
    found: List[tuple[str, str]] = []
    for table_name, names in sorted(invalid.items()):
        for name in sorted(names):
            leftover = _REINDEX_LEFTOVER.match(name)
            if name in declared or (leftover and leftover["name"] in declared):
                found.append((table_name, name))
    return found


def _run(engine: Any, sql: str) -> None:
    # CONCURRENTLY cannot run inside a transaction block.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        c.exec_driver_sql(sql)


@contextmanager
def _one_worker(engine: Any) -> Iterator[bool]:
    """Whether this worker holds the step (always, off PostgreSQL): a
    session advisory lock, held while the step runs, tried and not waited
    for. The lock's connection holds no transaction, so concurrent builds
    do not wait on it."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        held = bool(
            c.execute(
                text("SELECT pg_try_advisory_lock(:key)"), {"key": _LOCK_KEY}
            ).scalar()
        )
        try:
            yield held
        finally:
            if held:
                c.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _LOCK_KEY})


def ensure_reference_indexes(engine: Any, metadata: MetaData) -> List[str]:
    """Create the missing reference indexes, rebuilding any left invalid;
    the names of those created."""
    from zephyrex.lib.Environment import env_bool

    if not env_bool("DB_ENSURE_REFERENCE_INDEXES", default=True):
        return []
    try:
        with _one_worker(engine) as held:
            if not held:
                logger.info("Reference indexes: another worker is ensuring them")
                return []
            return _ensure(engine, metadata)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"Reference index check skipped: {exc}")
        return []


def _ensure(engine: Any, metadata: MetaData) -> List[str]:
    invalid = invalid_indexes(engine)
    dropped: List[str] = []
    for table_name, name in _broken(metadata, invalid):
        try:
            _run(engine, _drop_sql(name, engine.dialect))
            dropped.append(name)
            invalid[table_name].discard(name)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Invalid index {name} not dropped: {exc}")
    if dropped:
        logger.warning(
            f"Dropped {len(dropped)} invalid index(es) an interrupted build "
            f"left: {', '.join(dropped)}"
        )
    left = sorted(name for names in invalid.values() for name in names)
    if left:
        # Not a reference index the models declare: an operator's to repair.
        logger.warning(f"Invalid index(es) left as they are: {', '.join(left)}")
    created = []
    for index in missing_reference_indexes(engine, metadata, invalid):
        try:
            _run(engine, _create_sql(index, engine.dialect))
            created.append(str(index.name))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Reference index {index.name} not created: {exc}")
    if created:
        logger.info(
            f"Created {len(created)} missing reference index(es): {', '.join(created)}"
        )
    return created

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Give an existing table the columns extensions add to it.

An ``@extension_model`` adds fields to another model, and so columns to that
model's table (ai_prompts' ``prompt_id`` on conversations' messages). The
extension's migration can add the column only where the table already
exists, and is recorded as applied either way: a database given ai_prompts
first and conversations later got its messages table without the column,
and every message naming a prompt failed. At boot, after migrations,
:func:`ensure_extension_columns` adds each such column a table in the
database lacks, as the model declares it:

- the column's type, nullability, default and comment, and its foreign key
  (the model's own constraint, so its name is the one ``create_all`` gives);
  a reference column's index is the reference-index step's, which runs next;
- only a column the model declares nullable or with a server default: rows
  already in the table can hold nothing else, so a missing NOT NULL column
  without one refuses the boot, naming the extension, table and column;
- a table not in the database is skipped: whatever makes it makes it whole;
- nothing missing, nothing done and nothing logged;
- processes booting together add a column once (see ``_add``), and one the
  database refuses (a role without ALTER) fails the boot with the SQL to run
  by hand, naming the table and column.

``DB_ENSURE_EXTENSION_COLUMNS=false`` turns the step off.
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterable, List, Tuple

from sqlalchemy import Column, inspect, text
from sqlalchemy.schema import AddConstraint, CreateColumn, SetColumnComment

from zephyrex.lib.Logging import logger


def _extension_name(extension: Any) -> str:
    """``ai_prompts`` for a class defined under ``zephyrex.extensions.ai_prompts``."""
    parts = (getattr(extension, "__module__", "") or "").split(".")
    if len(parts) >= 3 and parts[:2] == ["zephyrex", "extensions"]:
        return parts[2]
    if len(parts) >= 2 and parts[0] == "extensions":
        return parts[1]
    return ".".join(parts)


def missing_extension_columns(
    engine: Any,
    extension_models: Dict[Any, Iterable[Any]],
    db_models: Dict[Any, Any],
) -> List[Tuple[str, Column]]:
    """``(extension, column)`` for each column an extension adds to another
    model's table that the table in the database lacks."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing: List[Tuple[str, Column]] = []
    for target, extensions in extension_models.items():
        table = getattr(db_models.get(target), "__table__", None)
        if table is None or table.name not in tables:
            continue
        present = {column["name"] for column in inspector.get_columns(table.name)}
        for extension in extensions:
            for name in getattr(extension, "model_fields", {}):
                column = table.c.get(name)
                if column is None or name in present:
                    continue
                missing.append((_extension_name(extension), column))
                present.add(name)
    return missing


def _add_sql(column: Column, dialect: Any) -> List[str]:
    """The statements that add ``column`` to its table as the model has it."""
    quote = dialect.identifier_preparer
    table = quote.format_table(column.table)
    spec = str(CreateColumn(column).compile(dialect=dialect))
    statements = []
    if dialect.name == "sqlite":
        # SQLite adds no constraint to a table, but takes a column's
        # reference inline.
        for fk in column.foreign_keys:
            target_table, target_column = fk.target_fullname.rsplit(".", 1)
            spec += f" REFERENCES {quote.quote(target_table)} ({quote.quote(target_column)})"
        statements.append(f"ALTER TABLE {table} ADD COLUMN {spec}")
        return statements
    add = "ADD COLUMN IF NOT EXISTS" if dialect.name == "postgresql" else "ADD COLUMN"
    statements.append(f"ALTER TABLE {table} {add} {spec}")
    for fk in column.foreign_keys:
        if fk.constraint is not None:
            statements.append(
                str(AddConstraint(fk.constraint).compile(dialect=dialect))
            )
    if column.comment and dialect.supports_comments:
        statements.append(str(SetColumnComment(column).compile(dialect=dialect)))
    return statements


def _has_column(bind: Any, column: Column) -> bool:
    return column.name in {
        found["name"] for found in inspect(bind).get_columns(column.table.name)
    }


def _lock_key(column: Column) -> int:
    """A PostgreSQL advisory lock key for one table column (a signed 64-bit
    integer, the same in every process)."""
    digest = hashlib.sha1(f"{column.table.name}.{column.name}".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


def _add(engine: Any, column: Column, statements: List[str]) -> bool:
    """Run ``statements``; whether this call added the column (False: a
    process booting beside this one had already).

    Workers and processes boot together, outside the migration lock. On
    PostgreSQL an advisory lock held for the transaction lets one of them
    add the column and its constraint, and the others then find it there;
    elsewhere a second ALTER fails on the duplicate column, and the caller
    looks again."""
    with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            connection.execute(
                text("SELECT pg_advisory_xact_lock(:key)"), {"key": _lock_key(column)}
            )
            if _has_column(connection, column):
                return False
        for sql in statements:
            connection.exec_driver_sql(sql)
    return True


def ensure_extension_columns(
    engine: Any,
    extension_models: Dict[Any, Iterable[Any]],
    db_models: Dict[Any, Any],
) -> List[str]:
    """Add the missing extension columns; ``table.column`` for each this
    call added. Nothing missing: nothing done and nothing logged. Raises
    RuntimeError for a missing column rows cannot be given, and for one the
    database would not let this boot add (the SQL to run by hand named)."""
    from zephyrex.lib.Environment import env_bool

    if not env_bool("DB_ENSURE_EXTENSION_COLUMNS", default=True):
        return []
    missing = missing_extension_columns(engine, extension_models, db_models)
    refused = [
        f"{extension}: {column.table.name}.{column.name}"
        for extension, column in missing
        if not column.nullable and column.server_default is None
    ]
    if refused:
        raise RuntimeError(
            "Extension columns missing from existing tables, NOT NULL and "
            "without a server default, so the rows already there cannot be "
            "given one; add them with a migration: " + ", ".join(refused)
        )
    added = []
    for extension, column in missing:
        name = f"{column.table.name}.{column.name}"
        statements = _add_sql(column, engine.dialect)
        try:
            added_here = _add(engine, column, statements)
        except Exception as exc:  # noqa: BLE001
            if _has_column(engine, column):
                continue  # another process booting beside this one added it
            raise RuntimeError(
                f"Extension column {name} for {extension} is missing and this "
                f"boot could not add it ({type(exc).__name__}: "
                f"{str(exc).splitlines()[0] if str(exc) else 'refused'}). "
                f"Run as a role that may alter {column.table.name}: "
                + "; ".join(statements)
            ) from exc
        if not added_here:
            continue
        logger.warning(
            f"Added extension column {name} for {extension}: the table was "
            f"made after {extension}'s migrations ran"
        )
        added.append(name)
    return added

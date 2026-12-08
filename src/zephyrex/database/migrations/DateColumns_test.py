# SPDX-License-Identifier: AGPL-3.0-or-later
"""Date columns are DATE on every database.

Each extension with a date field migrates to a DATE column and round-trips;
``ensure_date`` turns a model-built VARCHAR column to DATE on PostgreSQL,
keeping its dates and failing loudly on a value that is not one.
"""

import importlib.util
import os
from pathlib import Path
from types import ModuleType
from typing import Any, List, Tuple

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from zephyrex.database.migrations.ColumnTypes import ensure_date
from zephyrex.testing import fixtures
from zephyrex.testing.apps import boot

EXTENSIONS = Path(__file__).resolve().parents[2] / "extensions"

# extension -> (its date migration, [(table, column)])
CASES = {
    "agreements": ("002_date_columns.py", [("agreements", "revisit_on")]),
    "media": ("003_date_columns.py", [("watch_list_titles", "watched_on")]),
    "rota": (
        "002_date_columns.py",
        [("rotas", "starts_on"), ("rota_swaps", "night")],
    ),
}


def _is_date(connection: Any, table: str, column: str) -> bool:
    found = next(
        c for c in sa.inspect(connection).get_columns(table) if c["name"] == column
    )
    kind = found["type"]
    if connection.dialect.name == "sqlite":
        # SQLite reports the declared type name.
        return str(kind).upper() == "DATE"
    return isinstance(kind, sa.Date) and not isinstance(kind, sa.DateTime)


def _migration(extension: str, filename: str) -> ModuleType:
    path = EXTENSIONS / extension / "migrations" / "versions" / filename
    spec = importlib.util.spec_from_file_location(f"dc_{extension}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine: Any, fn: Any) -> None:
    with engine.connect() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context), context.begin_transaction():
            fn()
        connection.commit()


@pytest.mark.parametrize("extension", sorted(CASES))
def test_the_date_columns_are_dates_and_the_migration_round_trips(
    extension: str, tmp_path: Path
) -> None:
    filename, columns = CASES[extension]
    app = boot(extension, tmp_path, "datecols", migrated_only=True)
    try:
        engine = app.state.model_registry.DB.manager.engine
        metadata = app.state.model_registry.DB.manager.Base.metadata
        for table, column in columns:
            declared = metadata.tables[table].c[column].type
            assert isinstance(declared, sa.Date), (table, column, declared)
        module = _migration(extension, filename)
        for step in (module.downgrade, module.upgrade):
            _run(engine, step)
            with engine.connect() as connection:
                for table, column in columns:
                    assert _is_date(connection, table, column), (table, column)
    finally:
        fixtures.dispose_test_app(app)


def _probe(engine: Any, values: List[Tuple[str, str]]) -> None:
    with engine.begin() as connection:
        connection.execute(sa.text("DROP TABLE IF EXISTS dc_probe"))
        connection.execute(
            sa.text("CREATE TABLE dc_probe (id VARCHAR PRIMARY KEY, d VARCHAR)")
        )
        for row_id, value in values:
            connection.execute(
                sa.text("INSERT INTO dc_probe (id, d) VALUES (:i, :d)"),
                {"i": row_id, "d": value},
            )


@pytest.mark.skipif(
    os.environ.get("DATABASE_TYPE") != "postgresql",
    reason="only PostgreSQL holds a VARCHAR date apart from a DATE",
)
def test_a_model_built_varchar_column_becomes_a_date_on_postgresql(
    tmp_path: Path,
) -> None:
    app = boot("agreements", tmp_path, "dcprobe", migrated_only=True)
    engine = app.state.model_registry.DB.manager.engine
    try:
        _probe(engine, [("a", "2026-06-01"), ("b", "2026-06-01 00:00:00")])
        _run(engine, lambda: ensure_date("dc_probe", "d"))
        with engine.connect() as connection:
            assert _is_date(connection, "dc_probe", "d")
            days = dict(
                connection.execute(sa.text("SELECT id, d FROM dc_probe")).tuples().all()
            )
        assert {k: v.isoformat() for k, v in days.items()} == {
            "a": "2026-06-01",
            "b": "2026-06-01",
        }
        _run(engine, lambda: ensure_date("dc_probe", "d"))  # already DATE: unchanged

        _probe(engine, [("a", "2026-06-01"), ("bad", "not a date")])
        with pytest.raises(sa.exc.DataError):
            _run(engine, lambda: ensure_date("dc_probe", "d"))
        with engine.connect() as connection:
            assert not _is_date(connection, "dc_probe", "d")  # nothing lost
            count = connection.execute(sa.text("SELECT count(*) FROM dc_probe"))
            assert count.scalar() == 2
    finally:
        with engine.begin() as connection:
            connection.execute(sa.text("DROP TABLE IF EXISTS dc_probe"))
        fixtures.dispose_test_app(app)

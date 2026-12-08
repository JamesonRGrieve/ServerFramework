# SPDX-License-Identifier: AGPL-3.0-or-later
"""The 002 migration removes delivery rows naming no notification, keeps
those naming a (possibly soft-deleted) one, and adds the foreign key."""

import importlib.util
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_MIGRATION = (
    Path(__file__).parent / "migrations" / "versions" / "002_notification_reference.py"
)
_SCHEMA = [
    "CREATE TABLE notifications (id VARCHAR PRIMARY KEY, deleted_at DATETIME)",
    "CREATE TABLE user_notifications (id VARCHAR PRIMARY KEY,"
    " notification_id VARCHAR NOT NULL)",
    "INSERT INTO notifications VALUES ('live', NULL), ('gone', '2026-01-01')",
    "INSERT INTO user_notifications VALUES ('d1', 'live'), ('d2', 'gone'),"
    " ('d3', 'nothing')",
]


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("notification_reference", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_orphans_go_and_the_key_holds() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        for statement in _SCHEMA:
            connection.execute(sa.text(statement))
        migration = _load_migration()
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()  # idempotent: the key is already there

        remaining = connection.execute(
            sa.text("SELECT id FROM user_notifications ORDER BY id")
        ).all()
        assert [row.id for row in remaining] == ["d1", "d2"]
        keys = sa.inspect(connection).get_foreign_keys("user_notifications")
        assert [(k["referred_table"], k["constrained_columns"]) for k in keys] == [
            ("notifications", ["notification_id"])
        ]

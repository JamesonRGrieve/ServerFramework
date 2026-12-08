# SPDX-License-Identifier: AGPL-3.0-or-later
"""The 003 migration keeps one live invitation per code: duplicates keep the
code on the newest row only, soft-deleted rows are left alone, and the
partial unique index then refuses a second live holder."""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any, List, Tuple

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

_MIGRATION = (
    Path(__file__).parent / "migrations" / "versions" / "003_unique_live_codes.py"
)
_SCHEMA = [
    "CREATE TABLE invitations (id VARCHAR PRIMARY KEY, code VARCHAR,"
    " created_at DATETIME, deleted_at DATETIME)",
]
_ROWS = [
    # Two live rows share SHARED (newest keeps it); a revoked third holds it
    # too and is untouched; UNIQUE and a code-less row are left alone.
    "INSERT INTO invitations VALUES"
    " ('old', 'SHARED', '2026-01-01', NULL),"
    " ('new', 'SHARED', '2026-02-01', NULL),"
    " ('revoked', 'SHARED', '2026-03-01', '2026-03-02'),"
    " ('alone', 'UNIQUE', '2026-01-01', NULL),"
    " ('none', NULL, '2026-01-01', NULL)",
]


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("unique_live_codes", _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _codes(connection: Any) -> List[Tuple[Any, ...]]:
    return sorted(connection.execute(sa.text("SELECT id, code FROM invitations")).all())


def test_duplicates_keep_the_code_on_the_newest_and_the_index_holds():
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        for statement in [*_SCHEMA, *_ROWS]:
            connection.execute(sa.text(statement))
        migration = _load_migration()
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()  # idempotent: the index is already there

        assert _codes(connection) == [
            ("alone", "UNIQUE"),
            ("new", "SHARED"),
            ("none", None),
            ("old", None),
            ("revoked", "SHARED"),
        ]
        # A revoked row may share a live code; a second live one may not.
        connection.execute(
            sa.text(
                "INSERT INTO invitations VALUES"
                " ('revoked2', 'UNIQUE', '2026-04-01', '2026-04-02')"
            )
        )
        with pytest.raises(sa.exc.IntegrityError):
            with connection.begin_nested():
                connection.execute(
                    sa.text(
                        "INSERT INTO invitations VALUES"
                        " ('again', 'UNIQUE', '2026-04-01', NULL)"
                    )
                )


def test_the_migration_and_the_model_declare_the_same_index():
    from zephyrex.extensions.auth_invitations.BLL_Invitations import (
        LIVE_CODE_INDEX,
        LIVE_CODE_PREDICATE,
        InvitationModel,
    )

    migration = _load_migration()
    assert migration.INDEX == LIVE_CODE_INDEX
    assert migration.LIVE_CODE == LIVE_CODE_PREDICATE
    (declared,) = InvitationModel.table_indexes
    assert declared.unique and declared.columns == ("code",)

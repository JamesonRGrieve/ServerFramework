# SPDX-License-Identifier: AGPL-3.0-or-later
"""Migration ``provider_instance_operator_unowned`` clears ``user_id`` where
a root- or system-scoped provider instance names ROOT or SYSTEM as its
user, deleted ones included, and touches nothing else; downgrade is a
no-op."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Dict, Iterator, Optional

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from zephyrex.lib.Environment import env

NAME = "provider_instance_operator_unowned"
PATH = Path(__file__).parent / "versions" / f"{NAME}.py"


def migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location(NAME, PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def conn() -> Iterator[sa.Connection]:
    engine = sa.create_engine("sqlite://")
    meta = sa.MetaData()
    sa.Table(
        "provider_instances",
        meta,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("scope", sa.String),
        sa.Column("user_id", sa.String),
        sa.Column("team_id", sa.String),
        sa.Column("deleted_at", sa.DateTime),
    )
    meta.create_all(engine)
    try:
        with engine.begin() as connection:
            yield connection
    finally:
        engine.dispose()


def instance(
    conn: sa.Connection,
    row_id: str,
    scope: str,
    user_id: Optional[str],
    team_id: Optional[str] = None,
    deleted: bool = False,
) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO provider_instances (id, scope, user_id, team_id, deleted_at)"
            " VALUES (:i, :s, :u, :t, CASE WHEN :d THEN CURRENT_TIMESTAMP END)"
        ),
        {"i": row_id, "s": scope, "u": user_id, "t": team_id, "d": deleted},
    )


def users(conn: sa.Connection) -> Dict[str, Optional[str]]:
    return {
        row.id: row.user_id
        for row in conn.execute(sa.text("SELECT id, user_id FROM provider_instances"))
    }


def run(conn: sa.Connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(migration(), step)()


def test_operator_scoped_rows_naming_the_server_are_cleared(conn):
    root, system = env("ROOT_ID"), env("SYSTEM_ID")
    instance(conn, "root-by-root", "root", root)
    instance(conn, "system-by-system", "system", system)
    instance(conn, "root-by-system", "root", system)
    instance(conn, "deleted-root", "root", root, deleted=True)
    run(conn, "upgrade")
    assert users(conn) == {
        "root-by-root": None,
        "system-by-system": None,
        "root-by-system": None,
        "deleted-root": None,
    }


def test_everything_else_is_left_alone(conn):
    root = env("ROOT_ID")
    instance(conn, "user-scoped-root", "user", root)
    instance(conn, "team-scoped-root", "team", root)
    instance(conn, "root-naming-a-user", "root", "someone")
    instance(conn, "root-naming-a-team", "root", None, team_id="a-team")
    instance(conn, "root-unowned", "root", None)
    before = users(conn)
    run(conn, "upgrade")
    assert users(conn) == before


def test_a_second_run_changes_nothing(conn):
    instance(conn, "root-by-root", "root", env("ROOT_ID"))
    run(conn, "upgrade")
    assert migration().clear_server_users(conn) == 0


def test_downgrade_changes_nothing(conn):
    instance(conn, "root-unowned", "root", None)
    instance(conn, "user-scoped-root", "user", env("ROOT_ID"))
    before = users(conn)
    run(conn, "downgrade")
    assert users(conn) == before


def test_it_follows_the_head_it_was_written_on():
    module = migration()
    assert module.revision == NAME
    assert module.down_revision == "provider_extensions_dedup"

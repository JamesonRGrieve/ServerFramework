# SPDX-License-Identifier: AGPL-3.0-or-later
"""Migration ``provider_extensions_dedup`` deletes the duplicate live
provider-extension links the seeder added at every boot, keeping the oldest
of each, moves the ability links that pointed at a deleted one, and adds a
live-rows unique index; downgrade drops the index only."""

from __future__ import annotations

import importlib.util
import logging
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any, Iterator, List, Tuple

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

NAME = "provider_extensions_dedup"
PATH = Path(__file__).parent / "versions" / f"{NAME}.py"
T0 = datetime(2026, 1, 1)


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
        "provider_extensions",
        meta,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("provider_id", sa.String, nullable=False),
        sa.Column("extension_id", sa.String, nullable=False),
        sa.Column("created_at", sa.DateTime),
        sa.Column("deleted_at", sa.DateTime),
    )
    sa.Table(
        "provider_extension_abilities",
        meta,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("provider_extension_id", sa.String, nullable=False),
        sa.Column("ability_id", sa.String, nullable=False),
        sa.Column("deleted_at", sa.DateTime),
    )
    meta.create_all(engine)
    try:
        with engine.begin() as connection:
            yield connection
    finally:
        engine.dispose()


def link(
    conn: sa.Connection,
    link_id: str,
    provider: str,
    extension: str,
    minutes: int,
    deleted: bool = False,
) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO provider_extensions"
            " (id, provider_id, extension_id, created_at, deleted_at)"
            " VALUES (:i, :p, :e, :c, :d)"
        ),
        {
            "i": link_id,
            "p": provider,
            "e": extension,
            "c": T0 + timedelta(minutes=minutes),
            "d": T0 if deleted else None,
        },
    )


def ability(conn: sa.Connection, row_id: str, link_id: str, ability_id: str) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO provider_extension_abilities"
            " (id, provider_extension_id, ability_id) VALUES (:i, :l, :a)"
        ),
        {"i": row_id, "l": link_id, "a": ability_id},
    )


def links(conn: sa.Connection) -> List[Tuple[str, bool]]:
    """Every link's id, and whether it is soft-deleted."""
    return [
        (row.id, row.deleted_at is not None)
        for row in conn.execute(
            sa.text("SELECT id, deleted_at FROM provider_extensions ORDER BY id")
        )
    ]


def ability_links(conn: sa.Connection) -> List[Tuple[str, str]]:
    return [
        (row.id, row.provider_extension_id)
        for row in conn.execute(
            sa.text(
                "SELECT id, provider_extension_id FROM provider_extension_abilities"
                " ORDER BY id"
            )
        )
    ]


def run(conn: sa.Connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(migration(), step)()


def seeded(conn: sa.Connection) -> None:
    """Three boots' worth of the sendgrid/email link, one smtp2go/email
    link, and an older soft-deleted sendgrid/email link; abilities on a
    duplicate and on the oldest."""
    link(conn, "sg-old-deleted", "sendgrid", "email", -10, deleted=True)
    link(conn, "sg-1", "sendgrid", "email", 0)
    link(conn, "sg-2", "sendgrid", "email", 5)
    link(conn, "sg-3", "sendgrid", "email", 10)
    link(conn, "smtp", "smtp2go", "email", 0)
    ability(conn, "a-send-1", "sg-1", "send")
    ability(conn, "a-send-3", "sg-3", "send")
    ability(conn, "a-inbox-2", "sg-2", "inbox")


def test_keeps_the_oldest_live_link_and_moves_its_abilities(
    conn: sa.Connection, caplog: Any
) -> None:
    seeded(conn)
    with caplog.at_level(logging.WARNING):
        run(conn, "upgrade")
    assert links(conn) == [
        ("sg-1", False),
        ("sg-old-deleted", True),
        ("smtp", False),
    ]
    assert ability_links(conn) == [
        ("a-inbox-2", "sg-1"),
        ("a-send-1", "sg-1"),
        ("a-send-3", "sg-1"),
    ]
    # send is now linked twice to sg-1: left in place, and counted.
    assert "2 duplicate link(s) deleted" in caplog.text
    assert "2 ability link(s) moved" in caplog.text
    assert "1 ability link(s) now repeating" in caplog.text


def test_the_index_refuses_a_second_live_link_but_not_a_deleted_one(
    conn: sa.Connection,
) -> None:
    seeded(conn)
    run(conn, "upgrade")
    link(conn, "sg-again-deleted", "sendgrid", "email", 20, deleted=True)
    with pytest.raises(sa.exc.IntegrityError):
        link(conn, "sg-again", "sendgrid", "email", 20)


def test_a_second_run_finds_nothing(conn: sa.Connection) -> None:
    seeded(conn)
    run(conn, "upgrade")
    assert migration().dedupe(conn) == {"removed": 0, "repointed": 0, "twice": 0}


def test_downgrade_drops_the_index_only(conn: sa.Connection) -> None:
    seeded(conn)
    run(conn, "upgrade")
    run(conn, "downgrade")
    assert "uq_provider_extensions_live" not in {
        index["name"] for index in sa.inspect(conn).get_indexes("provider_extensions")
    }
    link(conn, "sg-again", "sendgrid", "email", 20)
    assert ("sg-2", False) not in links(conn)


def test_the_revision_follows_the_rotation_links_dedup() -> None:
    module = migration()
    assert module.revision == NAME
    assert module.down_revision == "rotation_root_links_dedup"

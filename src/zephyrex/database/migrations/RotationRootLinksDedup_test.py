# SPDX-License-Identifier: AGPL-3.0-or-later
"""Migration ``rotation_root_links_dedup`` removes the duplicate links the
seeder added to root rotations at every boot, keeping the oldest per
provider instance, without breaking a chain or touching an operator's
rotation; a second run removes nothing."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Dict, Iterator, Optional

import pytest
import sqlalchemy as sa

from zephyrex.lib.Environment import env

NAME = "rotation_root_links_dedup"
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
        "rotations",
        meta,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("name", sa.String),
        sa.Column("deleted_at", sa.DateTime),
    )
    sa.Table(
        "rotation_provider_instances",
        meta,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("rotation_id", sa.String),
        sa.Column("provider_instance_id", sa.String),
        sa.Column("parent_id", sa.String),
        sa.Column("created_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime),
        sa.Column("updated_by_user_id", sa.String),
        sa.Column("deleted_at", sa.DateTime),
        sa.Column("deleted_by_user_id", sa.String),
    )
    meta.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO rotations (id, name) VALUES ('r', 'Root_Email'),"
                " ('m', 'Root_Auth_Mfa'), ('u', 'Root_my rotation')"
            )
        )
        yield connection


def link(
    conn: sa.Connection,
    link_id: str,
    rotation: str,
    instance: str,
    minutes: int,
    parent: Optional[str] = None,
) -> None:
    conn.execute(
        sa.text(
            "INSERT INTO rotation_provider_instances"
            " (id, rotation_id, provider_instance_id, parent_id, created_at)"
            " VALUES (:i, :r, :p, :parent, :c)"
        ),
        {
            "i": link_id,
            "r": rotation,
            "p": instance,
            "parent": parent,
            "c": T0 + timedelta(minutes=minutes),
        },
    )


def live(conn: sa.Connection) -> Dict[str, Optional[str]]:
    rows = conn.execute(
        sa.text(
            "SELECT id, parent_id FROM rotation_provider_instances"
            " WHERE deleted_at IS NULL"
        )
    )
    return {row.id: row.parent_id for row in rows}


def test_keeps_the_oldest_and_repoints_children(conn):
    # Three boots each added Root_Sendgrid's link; an operator hung a
    # Mailgun link under the second one.
    link(conn, "s1", "r", "sendgrid", 0)
    link(conn, "s2", "r", "sendgrid", 5)
    link(conn, "s3", "r", "sendgrid", 10)
    link(conn, "mg", "r", "mailgun", 20, parent="s2")
    link(conn, "a1", "m", "totp", 0)
    link(conn, "a2", "m", "totp", 1)

    removed = migration().dedupe(conn)

    assert removed == {"r": 2, "m": 1}
    assert live(conn) == {"s1": None, "mg": "s1", "a1": None}
    gone = (
        conn.execute(
            sa.text(
                "SELECT DISTINCT deleted_by_user_id FROM rotation_provider_instances"
                " WHERE deleted_at IS NOT NULL"
            )
        )
        .scalars()
        .all()
    )
    assert gone == [env("SYSTEM_ID")]


def test_a_kept_link_under_its_own_duplicate_takes_the_parent_above(conn):
    link(conn, "head", "r", "smtp2go", 0)
    link(conn, "d2", "r", "sendgrid", 5, parent="head")
    link(conn, "d1", "r", "sendgrid", 1, parent="d2")  # oldest, under d2

    migration().dedupe(conn)

    assert live(conn) == {"head": None, "d1": "head"}


def test_an_operators_rotation_and_single_links_are_left_alone(conn):
    link(conn, "u1", "u", "sendgrid", 0)
    link(conn, "u2", "u", "sendgrid", 1)
    link(conn, "one", "r", "sendgrid", 0)

    assert migration().dedupe(conn) == {}
    assert live(conn) == {"u1": None, "u2": None, "one": None}


def test_a_second_run_removes_nothing(conn):
    link(conn, "s1", "r", "sendgrid", 0)
    link(conn, "s2", "r", "sendgrid", 5)
    module = migration()
    assert module.dedupe(conn) == {"r": 1}
    assert module.dedupe(conn) == {}


@pytest.mark.parametrize(
    "name, root",
    [
        ("Root_Email", True),
        ("Root_Auth_Mfa", True),
        ("Root_my rotation", False),
        ("root_email", False),
        ("Root_", False),
    ],
)
def test_root_rotation_names(name, root):
    assert migration().is_root_rotation_name(name) is root

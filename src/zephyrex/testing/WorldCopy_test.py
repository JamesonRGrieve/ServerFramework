# SPDX-License-Identifier: AGPL-3.0-or-later
"""testing.WorldCopy: copies of an extension's rows get new ids, point at
each other's copies, keep their owner, and say what they could not copy."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    event,
    func,
    insert,
    select,
    text,
    update,
)

from zephyrex.testing.WorldCopy import copy_world, extension_tables, remove_world

metadata = MetaData()
users = Table("users", metadata, Column("id", String, primary_key=True))
systems = Table(
    "systems",
    metadata,
    Column("id", String, primary_key=True),
    Column("slug", String, unique=True),
    Column("owner_id", String, ForeignKey("users.id")),
    info={"extension": "rpg"},
)
traits = Table(
    "traits",
    metadata,
    Column("id", String, primary_key=True),
    Column("system_id", String, ForeignKey("systems.id")),
    Column("name", String),
    info={"extension": "rpg"},
)
records = Table(  # polymorphic: entity_id names a trait with no foreign key
    "records",
    metadata,
    Column("id", String, primary_key=True),
    Column("entity_id", String),
    info={"extension": "rpg"},
)
counters = Table(
    "counters",
    metadata,
    Column("id", Integer, primary_key=True),
    info={"extension": "rpg"},
)


@pytest.fixture
def engine() -> Any:
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(insert(users), [{"id": "u1"}])
        conn.execute(insert(systems), [{"id": "s1", "slug": "dh", "owner_id": "u1"}])
        conn.execute(
            insert(traits),
            [
                {"id": "t1", "system_id": "s1", "name": "Strength"},
                {"id": "t2", "system_id": "s1", "name": "Agility"},
            ],
        )
        conn.execute(insert(records), [{"id": "r1", "entity_id": "t1"}])
        conn.execute(insert(counters), [{"id": 1}])
    yield engine
    engine.dispose()


def _rows(engine: Any, table: Table) -> list:
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(table))]


def test_extension_tables_are_its_own_in_dependency_order() -> None:
    names = [t.name for t in extension_tables(metadata, "rpg")]
    assert "users" not in names
    assert names.index("systems") < names.index("traits")


def test_copies_point_at_each_others_rows_and_keep_their_owner(engine: Any) -> None:
    result = copy_world(engine, extension_tables(metadata, "rpg"), 2)
    assert result.copied == {"systems": 2, "traits": 4, "records": 2}
    systems_now = _rows(engine, systems)
    assert len(systems_now) == 3
    assert {s["owner_id"] for s in systems_now} == {"u1"}  # owner kept
    assert len({s["slug"] for s in systems_now}) == 3  # unique column suffixed
    copies = [s["id"] for s in systems_now if s["id"] != "s1"]
    for copy in copies:
        traits_of = [t for t in _rows(engine, traits) if t["system_id"] == copy]
        assert sorted(t["name"] for t in traits_of) == ["Agility", "Strength"]
    # The polymorphic reference follows its trait's copy, not the original.
    trait_ids = {t["id"] for t in _rows(engine, traits)}
    entity_ids = [r["entity_id"] for r in _rows(engine, records)]
    assert entity_ids.count("t1") == 1
    assert all(e in trait_ids for e in entity_ids)


def test_a_table_it_cannot_copy_is_named(engine: Any) -> None:
    result = copy_world(engine, extension_tables(metadata, "rpg"), 1)
    assert "counters" in result.skipped
    with engine.connect() as conn:
        assert conn.execute(select(func.count()).select_from(counters)).scalar() == 1


def test_no_copies_changes_nothing(engine: Any) -> None:
    result = copy_world(engine, extension_tables(metadata, "rpg"), 0)
    assert not result.copied and len(_rows(engine, traits)) == 2


def test_removing_the_copies_leaves_what_was_there(engine: Any) -> None:
    """Else the next probe on the database copies the copies."""
    tables = extension_tables(metadata, "rpg")
    before = {t.name: _rows(engine, t) for t in tables}
    result = copy_world(engine, tables, 3)
    with engine.begin() as conn:  # a test's own row, made meanwhile, stays
        conn.execute(insert(records), [{"id": "r2", "entity_id": "t2"}])
    remove_world(engine, tables, result)
    before["records"].append({"id": "r2", "entity_id": "t2"})
    assert {t.name: _rows(engine, t) for t in tables} == before


def test_copies_another_row_names_are_warned_of() -> None:
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
    metadata.create_all(engine)
    try:
        with engine.begin() as conn:
            conn.execute(insert(systems), [{"id": "s1", "slug": "dh"}])
        result = copy_world(engine, [systems], 1)
        [copy] = result.keys["systems"]
        with engine.begin() as conn:
            conn.execute(insert(traits), [{"id": "t1", "system_id": copy}])
        with pytest.warns(UserWarning, match="1 copied rows stay in systems"):
            remove_world(engine, [systems], result)
    finally:
        engine.dispose()


def test_a_unique_index_only_the_database_holds_is_suffixed() -> None:
    """A migration's unique index the models don't declare (the sessions'
    ``session_key``) is unique all the same: copies get the suffix."""
    keys = MetaData()
    sessions = Table(
        "sessions",
        keys,
        Column("id", String, primary_key=True),
        Column("session_key", String),
    )
    engine = create_engine("sqlite://")
    keys.create_all(engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE UNIQUE INDEX uq_key ON sessions (session_key)"))
        conn.execute(insert(sessions), [{"id": "x1", "session_key": "k1"}])
    result = copy_world(engine, [sessions], 2)
    assert result.copied == {"sessions": 2}, result.skipped
    assert len({row["session_key"] for row in _rows(engine, sessions)}) == 3
    engine.dispose()


def test_rows_naming_one_another_are_copied_whatever_their_order() -> None:
    """A child read before its parent, and two roles that are each other's
    parent, with foreign keys enforced row by row."""
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda c, _: c.execute("PRAGMA foreign_keys=ON"))
    roles = Table(
        "roles",
        MetaData(),
        Column("id", String, primary_key=True),
        Column("parent_id", String, ForeignKey("roles.id")),
    )
    roles.create(engine)
    try:
        parents = {"a": "b", "b": "a", "c": "d", "d": None}
        with engine.begin() as conn:
            conn.execute(insert(roles), [{"id": i, "parent_id": None} for i in parents])
            for role, parent in parents.items():
                conn.execute(
                    update(roles).where(roles.c.id == role).values(parent_id=parent)
                )
        copied = copy_world(engine, [roles], 2)
        assert copied.copied == {"roles": 8} and not copied.skipped
        found = {r["id"]: r["parent_id"] for r in _rows(engine, roles)}
        made = {role: parent for role, parent in found.items() if role not in parents}
        assert {role: found[role] for role in parents} == parents
        assert set(made.values()) - {None} <= set(made)
        assert sum(parent is None for parent in made.values()) == 2
        assert sum(made.get(p) == role for role, p in made.items()) == 4
        remove_world(engine, [roles], copied)
        assert {r["id"]: r["parent_id"] for r in _rows(engine, roles)} == parents
    finally:
        engine.dispose()

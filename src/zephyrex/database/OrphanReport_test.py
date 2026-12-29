# SPDX-License-Identifier: AGPL-3.0-or-later
"""The orphan report counts what points to nothing, or to something deleted,
and changes nothing (SFO #143)."""

from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    create_engine,
    func,
    insert,
    select,
)
from sqlalchemy.engine import Engine

from zephyrex.cli.Admin_test import run
from zephyrex.cli.Context import ExitCode
from zephyrex.database.OrphanReport import EXAMPLES, orphan_report

METADATA = MetaData()
TEAMS = Table(
    "teams",
    METADATA,
    Column("id", String, primary_key=True),
    Column("parent_id", String, ForeignKey("teams.id")),
    Column("deleted_at", DateTime),
)
KINDS = Table("kinds", METADATA, Column("id", String, primary_key=True))
NOTES = Table(
    "notes",
    METADATA,
    Column("id", String, primary_key=True),
    Column("team_id", String, ForeignKey("teams.id")),
    Column("kind_id", String, ForeignKey("kinds.id")),
    Column("deleted_at", DateTime),
)
# A model of an extension whose table this database doesn't have.
ABSENT = Table(
    "absent",
    MetaData(),
    Column("id", String, primary_key=True),
)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    made = create_engine(f"sqlite:///{tmp_path / 'orphans.db'}")
    METADATA.create_all(made)
    try:
        yield made
    finally:
        made.dispose()


def _add(engine: Engine, table: Table, *rows: Any) -> None:
    with engine.begin() as connection:
        for row in rows:
            connection.execute(insert(table).values(**row))


def test_nothing_orphaned(engine: Engine) -> None:
    _add(engine, TEAMS, {"id": "t1"}, {"id": "t2", "parent_id": "t1"})
    _add(engine, NOTES, {"id": "n1", "team_id": "t1"}, {"id": "n2"})
    assert orphan_report(engine, METADATA) == {"checked": 3, "orphans": []}


def test_missing_and_deleted_are_told_apart(engine: Engine) -> None:
    now = func.now()
    _add(engine, TEAMS, {"id": "gone", "deleted_at": now}, {"id": "live"})
    _add(engine, TEAMS, {"id": "child", "parent_id": "gone"})
    _add(
        engine,
        NOTES,
        {"id": "a", "team_id": "gone"},
        {"id": "b", "team_id": "never"},
        {"id": "c", "team_id": "never", "deleted_at": now},
        {"id": "d", "team_id": "live", "kind_id": "never"},
    )
    assert orphan_report(engine, METADATA)["orphans"] == [
        {
            "table": "notes",
            "column": "kind_id",
            "references": "kinds",
            "missing": 1,
            "deleted": 0,
            "examples": ["d"],
        },
        {
            "table": "notes",
            "column": "team_id",
            "references": "teams",
            "missing": 1,
            "deleted": 1,
            "examples": ["a", "b"],
        },
        {
            "table": "teams",
            "column": "parent_id",
            "references": "teams",
            "missing": 0,
            "deleted": 1,
            "examples": ["child"],
        },
    ]


def test_it_shows_a_few_and_changes_nothing(engine: Engine) -> None:
    rows = [{"id": f"n{i}", "team_id": "never"} for i in range(EXAMPLES + 3)]
    _add(engine, NOTES, *rows)
    [found] = orphan_report(engine, METADATA)["orphans"]
    assert found["missing"] == EXAMPLES + 3
    assert len(found["examples"]) == EXAMPLES
    with engine.connect() as connection:
        left = connection.execute(select(func.count()).select_from(NOTES)).scalar()
    assert left == EXAMPLES + 3


def test_a_table_the_database_lacks_is_passed_over(engine: Engine) -> None:
    assert orphan_report(engine, ABSENT.metadata) == {"checked": 0, "orphans": []}


def test_the_command(server: Any) -> None:
    code, envelope = run(server, "orphans")
    assert code == ExitCode.OK, envelope
    assert envelope["result"]["checked"] > 10
    assert isinstance(envelope["result"]["orphans"], list)

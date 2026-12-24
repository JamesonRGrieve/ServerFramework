# SPDX-License-Identifier: AGPL-3.0-or-later
"""Inside ``read_memo()`` a manager's repeated ``get`` reads the database
once; a write, or the block closing, forgets what it read."""

from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager
from typing import Any, Iterator, List

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from zephyrex.logic.AbstractLogicManager.read_memo import (
    current_read_memo,
    may_write,
    read_memo,
)
from zephyrex.logic.BLL_Auth import TeamManager, UserTeamManager
from zephyrex.testing.factories import create_user


def _teams(server: Any, model_registry: Any) -> TeamManager:
    owner = create_user(server)
    return TeamManager(requester_id=owner.id, model_registry=model_registry)


@contextmanager
def _statements() -> Iterator[List[str]]:
    """The statements run in the block, on any engine."""
    seen: List[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        seen.append(statement)

    event.listen(Engine, "after_cursor_execute", _record)
    try:
        yield seen
    finally:
        event.remove(Engine, "after_cursor_execute", _record)


def test_a_repeated_get_reads_once(server: Any, model_registry: Any) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="read-once")
    with read_memo() as memo:
        first = teams.get(id=team.id)
        with _statements() as seen:
            second = teams.get(id=team.id)
    assert not [s for s in seen if teams.DB.__tablename__ in s]
    assert (memo.hits, memo.misses) == (1, 1)
    assert second == first


def test_an_answer_is_a_copy(server: Any, model_registry: Any) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="a-copy")
    with read_memo():
        first = teams.get(id=team.id)
        first.name = "changed by the caller"
        assert teams.get(id=team.id).name == "a-copy"


def test_a_write_forgets_what_was_read(server: Any, model_registry: Any) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="before")
    with read_memo():
        teams.get(id=team.id)
        teams.update(id=team.id, description="written in the block")
        assert teams.get(id=team.id).description == "written in the block"


def test_other_requesters_and_fields_read_for_themselves(
    server: Any, model_registry: Any
) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="per-key")
    others = _teams(server, model_registry)
    with read_memo() as memo:
        teams.get(id=team.id)
        teams.get(id=team.id, fields=["name"])
        try:
            others.get(id=team.id)
        except Exception:  # not theirs to read: what matters is that it read
            pass
    assert memo.hits == 0


def test_a_block_inside_a_block_joins_it(server: Any, model_registry: Any) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="joined")
    with read_memo() as outer:
        teams.get(id=team.id)
        with read_memo() as inner:
            teams.get(id=team.id)
        assert inner is outer
        assert current_read_memo() is outer
    assert outer.hits == 1


def test_a_thread_given_the_context_shares_the_block(
    server: Any, model_registry: Any
) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="threaded")
    with read_memo() as memo:
        teams.get(id=team.id)
        context = contextvars.copy_context()
        worker = threading.Thread(
            target=context.run, args=(lambda: teams.get(id=team.id),)
        )
        worker.start()
        worker.join()
    assert memo.hits == 1


def test_nothing_is_kept_outside_a_block(server: Any, model_registry: Any) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="outside")
    with read_memo():
        teams.get(id=team.id)
        left_open = contextvars.copy_context()
    assert current_read_memo() is None
    assert left_open.run(current_read_memo) is None
    with _statements() as seen:
        teams.get(id=team.id)
    assert [s for s in seen if teams.DB.__tablename__ in s]


@pytest.mark.parametrize(
    "statement, writes",
    [
        ("SELECT 1", False),
        ("WITH RECURSIVE t(id) AS (SELECT 1) SELECT id FROM t", False),
        ("WITH a AS (SELECT updated_at FROM teams) SELECT * FROM a", False),
        ("SAVEPOINT sa_1", False),
        ("UPDATE teams SET name = 'x'", True),
        ("INSERT INTO teams (id) VALUES ('x')", True),
        ("with a as (select 1) update teams set name = 'x'", True),
        ("WITH d AS (DELETE FROM teams RETURNING id) SELECT id FROM d", True),
        ("ROLLBACK TO SAVEPOINT sa_1", True),
    ],
)
def test_what_counts_as_a_write(statement: str, writes: bool) -> None:
    assert may_write(statement) is writes


def test_a_permission_filtered_read_between_two_gets_forgets_nothing(
    server: Any, model_registry: Any
) -> None:
    """Every read a non-root requester makes carries the accessible-teams
    CTE (``WITH RECURSIVE ... SELECT``); counted as a write, it emptied the
    block before any second read (rpg-ai measured 0 hits)."""
    teams = _teams(server, model_registry)
    team = teams.create(name="between")
    memberships = UserTeamManager(
        requester_id=teams.requester.id, model_registry=model_registry
    )
    with read_memo() as memo:
        teams.get(id=team.id)
        with _statements() as seen:
            teams.list(limit=5)
            memberships.list(limit=5)
        teams.get(id=team.id)
    assert [s for s in seen if s.lstrip().upper().startswith("WITH")]
    assert memo.hits == 1


def test_a_with_that_updates_forgets(server: Any, model_registry: Any) -> None:
    teams = _teams(server, model_registry)
    team = teams.create(name="with-update")
    table = teams.DB.__tablename__
    with read_memo() as memo:
        teams.get(id=team.id)
        engine = server.app.state.model_registry.database_manager.engine
        with engine.begin() as connection:
            connection.execute(
                text(
                    f"WITH t AS (SELECT 'none' AS id) UPDATE {table} "
                    "SET name = name WHERE id IN (SELECT id FROM t)"
                )
            )
        teams.get(id=team.id)
    assert memo.hits == 0

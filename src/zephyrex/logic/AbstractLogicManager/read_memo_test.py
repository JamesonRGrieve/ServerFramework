# SPDX-License-Identifier: AGPL-3.0-or-later
"""Inside ``read_memo()`` a manager's repeated ``get`` reads the database
once; a write, or the block closing, forgets what it read."""

from __future__ import annotations

import contextvars
import threading
from contextlib import contextmanager
from typing import Any, Iterator, List

from sqlalchemy import event
from sqlalchemy.engine import Engine

from zephyrex.logic.AbstractLogicManager.read_memo import (
    current_read_memo,
    read_memo,
)
from zephyrex.logic.BLL_Auth import TeamManager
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

# SPDX-License-Identifier: AGPL-3.0-or-later
"""list and search page, sort and shape their results the same way, on a
model with no column shadowing the database class's methods (TeamModel)."""

from __future__ import annotations

import uuid
from typing import Any, List, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.testing.factories import create_user


def _teams_named(
    server: Any, model_registry: Any, count: int = 5
) -> Tuple[TeamManager, List[Any], str]:
    """A manager and ``count`` of its owner's teams sharing a fresh tag,
    with the filter selecting them."""
    owner = create_user(server)
    teams = TeamManager(requester_id=owner.id, model_registry=model_registry)
    tag = uuid.uuid4().hex[:8]
    for index in range(count):
        teams.create(name=f"q-{tag}-{index}", description=tag)
    return teams, [teams.DB.description == tag], tag


def test_list_s_last_page_counts_only_its_filtered_rows(
    server: Any, model_registry: Any
) -> None:
    """The count behind page=-1 ignored filters=: with the owner's other
    teams (their own personal team) counted, the last page was off."""
    teams, only_tagged, tag = _teams_named(server, model_registry)
    teams.create(name=f"zz-other-{tag}")  # visible, not selected
    last = teams.list(filters=only_tagged, sort_by="name", page=-1, page_size=2)
    assert [team.name for team in last] == [f"q-{tag}-4"]


def test_search_s_last_page_is_the_end_of_the_results(
    server: Any, model_registry: Any
) -> None:
    teams, only_tagged, tag = _teams_named(server, model_registry)
    last = teams.search(filters=only_tagged, sort_by="name", page=-1, page_size=2)
    assert [team.name for team in last] == [f"q-{tag}-4"]


def test_search_refuses_an_unknown_sort_field(server: Any, model_registry: Any) -> None:
    teams, _, _ = _teams_named(server, model_registry, 1)
    with pytest.raises(HTTPException) as refused:
        teams.search(sort_by="no_such_field")
    assert refused.value.status_code == 422


def test_list_and_search_return_the_same_rows_as_the_same_model(
    server: Any, model_registry: Any
) -> None:
    teams, only_tagged, _ = _teams_named(server, model_registry, 3)
    listed = teams.list(filters=only_tagged, sort_by="name")
    searched = teams.search(filters=only_tagged, sort_by="name")
    assert [team.id for team in listed] == [team.id for team in searched]
    assert type(listed[0]) is type(searched[0])


def _order_of(
    monkeypatch: pytest.MonkeyPatch, teams: TeamManager, **read: Any
) -> List[str]:
    """The ORDER BY terms of the SQL ``teams.list(**read)`` builds, as
    ``table.column DIRECTION`` strings ([] for none)."""
    from zephyrex.database import AbstractDatabaseEntity as entity

    built: List[str] = []
    build_query = entity.build_query

    def recording(*args: Any, **kwargs: Any) -> Any:
        query = build_query(*args, **kwargs)
        built.append(str(query.statement))
        return query

    monkeypatch.setattr(entity, "build_query", recording)
    teams.list(**read)
    monkeypatch.setattr(entity, "build_query", build_query)
    assert len(built) == 1, built
    sql = " ".join(built[0].split())
    if " ORDER BY " not in sql:
        return []
    clause = sql.split(" ORDER BY ", 1)[1].split(" LIMIT ", 1)[0]
    return [term.strip() for term in clause.split(",")]


def test_a_page_with_no_sort_is_in_creation_order(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LIMIT/OFFSET with no ORDER BY: Postgres and MySQL may hand back the
    rows in any order query to query, so a page could repeat or skip one
    (SQLite's rowid order hid it)."""
    teams, only_tagged, _ = _teams_named(server, model_registry, 1)
    table = teams.DB.__tablename__
    assert _order_of(monkeypatch, teams, filters=only_tagged, page=1, page_size=2) == [
        f"{table}.created_at ASC",
        f"{table}.id ASC",
    ]


def test_a_row_type_with_no_creation_time_falls_back_to_id() -> None:
    from types import SimpleNamespace

    from sqlalchemy import Column, MetaData, String, Table

    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    table = Table("no_created_at", MetaData(), Column("id", String, primary_key=True))
    manager = SimpleNamespace(DB=SimpleNamespace(id=table.c.id))
    order = AbstractBLLManager._stable_order(manager, None, None, None, None)  # type: ignore[arg-type]
    assert [str(term) for term in order or []] == ["no_created_at.id ASC"]


def test_a_sort_that_may_tie_ends_with_id(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Teams sharing a description tie on it: id, in the sort's direction,
    decides between them."""
    teams, only_tagged, _ = _teams_named(server, model_registry, 1)
    table = teams.DB.__tablename__
    assert _order_of(
        monkeypatch,
        teams,
        filters=only_tagged,
        sort_by="description",
        page=1,
        page_size=2,
    ) == [f"{table}.description ASC", f"{table}.id ASC"]
    assert _order_of(
        monkeypatch,
        teams,
        filters=only_tagged,
        sort_by="description",
        sort_order="desc",
        page=1,
        page_size=2,
    ) == [f"{table}.description DESC", f"{table}.id DESC"]


def test_a_sort_by_id_is_not_repeated(
    server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    teams, only_tagged, _ = _teams_named(server, model_registry, 1)
    table = teams.DB.__tablename__
    assert _order_of(
        monkeypatch, teams, filters=only_tagged, sort_by="id", sort_order="desc"
    ) == [f"{table}.id DESC"]


def test_pages_with_no_sort_cover_every_row_once_in_creation_order(
    server: Any, model_registry: Any
) -> None:
    teams, only_tagged, tag = _teams_named(server, model_registry, 5)
    pages = [
        teams.list(filters=only_tagged, page=page, page_size=2) for page in (1, 2, 3)
    ]
    assert [team.name for page in pages for team in page] == [
        f"q-{tag}-{index}" for index in range(5)
    ]

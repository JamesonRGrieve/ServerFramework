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

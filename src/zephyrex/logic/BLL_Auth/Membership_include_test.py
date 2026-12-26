# SPDX-License-Identifier: AGPL-3.0-or-later
"""A membership read through the BLL with ``include`` carries its team and
its role, as the REST route does: a list and a get, as the member and as
ROOT. They once came back as None through the BLL while REST returned both."""

import uuid
from typing import Any, Dict

import pytest

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager, UserTeamManager
from zephyrex.testing.factories import create_user


@pytest.fixture
def membership(server: Any, model_registry: Any) -> Dict[str, Any]:
    """A team as the app makes one; its creator's membership row."""
    creator = create_user(server)
    name = f"incl {uuid.uuid4().hex[:8]}"
    team = TeamManager(requester_id=creator.id, model_registry=model_registry).create(
        name=name, description="a team"
    )
    (row,) = UserTeamManager.as_root(model_registry).list(
        user_id=creator.id, team_id=team.id
    )
    return {"user": str(creator.id), "team": str(team.id), "name": name, "row": row}


def _check(read: Any, membership: Dict[str, Any]) -> None:
    assert read.team is not None, read
    assert str(read.team.id) == membership["team"]
    assert read.team.name == membership["name"]
    assert read.role is not None, read
    assert str(read.role.id) == str(read.role_id) == env("ADMIN_ROLE_ID")


@pytest.mark.parametrize("as_root", [False, True], ids=["member", "root"])
def test_a_listed_membership_carries_its_team_and_role(
    model_registry: Any, membership: Dict[str, Any], as_root: bool
) -> None:
    manager = (
        UserTeamManager.as_root(model_registry)
        if as_root
        else UserTeamManager(
            requester_id=membership["user"], model_registry=model_registry
        )
    )
    (read,) = manager.list(
        user_id=membership["user"],
        team_id=membership["team"],
        include=["team", "role"],
    )
    _check(read, membership)


@pytest.mark.parametrize("as_root", [False, True], ids=["member", "root"])
def test_a_membership_got_by_id_carries_its_team_and_role(
    model_registry: Any, membership: Dict[str, Any], as_root: bool
) -> None:
    manager = (
        UserTeamManager.as_root(model_registry)
        if as_root
        else UserTeamManager(
            requester_id=membership["user"], model_registry=model_registry
        )
    )
    read = manager.get(id=membership["row"].id, include=["team", "role"])
    _check(read, membership)


def test_a_membership_got_by_id_and_team_checks_the_requesters_membership(
    server: Any, model_registry: Any, membership: Dict[str, Any]
) -> None:
    """``get(id=…, team_id=…)`` checks that the requester belongs to the
    team. It called the table class's read check, which needs a
    ``db_manager`` it was not given, so it raised TypeError (a 500)."""
    member = UserTeamManager(
        requester_id=membership["user"], model_registry=model_registry
    )
    read = member.get(id=membership["row"].id, team_id=membership["team"])
    assert str(read.id) == str(membership["row"].id)

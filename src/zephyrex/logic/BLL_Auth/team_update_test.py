# SPDX-License-Identifier: AGPL-3.0-or-later
"""Updating a team answers like reading one: one rule, no existence oracle.

``TeamManager.update`` used to run its own pre-check for every requester
other than ROOT or SYSTEM: a raw session read of the team, then a check that
the requester was its creator or any member. A team that existed but that
the requester could not see answered 403 "Not a member of this team", and a
missing one answered 404. So update told an outsider which team ids exist,
which a GET (404 for both) does not. The pre-check also admitted any member,
whatever their role. The core EDIT rule, which the base update applies,
already decides who may change a team (its creator, or a live member whose
role administers it), so it is the only check."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _update(registry: Any, requester_id: str, team_id: str, name: str) -> Any:
    return TeamManager(requester_id=requester_id, model_registry=registry).update(
        team_id, name=name
    )


def _refusal(registry: Any, requester_id: str, team_id: str) -> int:
    with pytest.raises(HTTPException) as refused:
        _update(registry, requester_id, team_id, "taken over")
    return refused.value.status_code


def _name(registry: Any, team_id: str) -> str:
    team = TeamManager(requester_id=env("ROOT_ID"), model_registry=registry).get(
        id=team_id
    )
    return str(team.name)


def test_a_hidden_team_and_a_missing_one_answer_alike(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    outsider = create_user(server)
    team = create_team(server, owner.id, name="hidden from outsiders")

    hidden = _refusal(registry, outsider.id, team.id)
    missing = _refusal(registry, outsider.id, str(uuid.uuid4()))

    assert hidden == 404
    assert missing == 404
    assert _name(registry, team.id) == "hidden from outsiders"


def test_a_member_whose_role_does_not_administer_the_team_cannot_update_it(
    server: Any,
) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    member = create_user(server)
    team = create_team(server, owner.id, name="kept by its admins")
    add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))

    assert _refusal(registry, member.id, team.id) in (403, 404)
    assert _name(registry, team.id) == "kept by its admins"


def test_an_admin_of_the_team_updates_it(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    admin = create_user(server)
    team = create_team(server, owner.id, name="before")
    add_user_to_team(server, admin.id, team.id, env("ADMIN_ROLE_ID"))

    _update(registry, admin.id, team.id, "after")

    assert _name(registry, team.id) == "after"

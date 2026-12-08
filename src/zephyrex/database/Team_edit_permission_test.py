# SPDX-License-Identifier: AGPL-3.0-or-later
"""Changing or deleting a team takes a team admin, as for the team's records.

The permission filter's branch for the ``teams`` table answered every level
with the VIEW rule: the requester's accessible teams (their own and the
parents of their own) or a team they created. So any member of a team, and
any member of one of its sub-teams, could rename or delete it. EDIT and
above now ask what they ask of a team-scoped record: a live membership in
that team under a role that administers it (``admin_role_ids``), or being
the team's creator."""

from typing import Any, Callable

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _teams(registry: Any, requester_id: str) -> TeamManager:
    return TeamManager(requester_id=requester_id, model_registry=registry)


def _refused(action: Callable[[], Any]) -> None:
    with pytest.raises(HTTPException) as refused:
        action()
    assert refused.value.status_code in (403, 404)


def _alive(registry: Any, team_id: str, name: str) -> None:
    team = TeamManager(requester_id=env("ROOT_ID"), model_registry=registry).get(
        id=team_id
    )
    assert team.name == name


def test_a_plain_member_can_neither_rename_nor_delete_the_team(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    member = create_user(server)
    team = create_team(server, owner.id, name="kept by its admins")
    add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
    mine = _teams(registry, member.id)

    assert mine.get(id=team.id).name == "kept by its admins"
    _refused(lambda: mine.update(team.id, name="renamed by a member"))
    _refused(lambda: mine.delete(id=team.id))
    _alive(registry, team.id, "kept by its admins")


def test_a_sub_team_member_can_neither_rename_nor_delete_the_parent(
    server: Any,
) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    sub_admin = create_user(server)
    parent = create_team(server, owner.id, name="the parent")
    create_team(server, sub_admin.id, name="the sub-team", parent_id=parent.id)
    theirs = _teams(registry, sub_admin.id)

    _refused(lambda: theirs.update(parent.id, name="renamed from below"))
    _refused(lambda: theirs.delete(id=parent.id))
    _alive(registry, parent.id, "the parent")


def test_an_admin_of_the_team_renames_it(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    admin = create_user(server)
    team = create_team(server, owner.id, name="before")
    add_user_to_team(server, admin.id, team.id, env("ADMIN_ROLE_ID"))

    _teams(registry, admin.id).update(team.id, name="after")

    _alive(registry, team.id, "after")


def test_the_creator_renames_the_team(server: Any) -> None:
    registry = server.app.state.model_registry
    owner = create_user(server)
    team = create_team(server, owner.id, name="named by its creator")

    _teams(registry, owner.id).update(team.id, name="renamed by its creator")

    _alive(registry, team.id, "renamed by its creator")

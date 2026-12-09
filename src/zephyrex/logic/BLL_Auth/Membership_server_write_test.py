# SPDX-License-Identifier: AGPL-3.0-or-later
"""A team admin changes the memberships the server wrote.

Every membership in the app is written by the server: the creator's by
TeamManager.create and an invitation's by its acceptance, both as ROOT.
UserTeamManager.update asked TeamAuthority, then wrote as the admin, and the
table layer refuses anyone but ROOT a change to a row ROOT created, so an
authorized admin could change no member's role. Once TeamAuthority allows
it, the change is written as the server. The stored row is what TeamAuthority
judged: its team and its member are fixed (422). A team keeps an admin."""

import uuid
from typing import Any, Dict

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager, UserTeamManager
from zephyrex.testing.factories import create_user


def _memberships(model_registry: Any, requester_id: str) -> UserTeamManager:
    return UserTeamManager(requester_id=requester_id, model_registry=model_registry)


def _row(model_registry: Any, user_id: str, team_id: str) -> Any:
    rows = UserTeamManager.as_root(model_registry).list(
        user_id=user_id, team_id=team_id
    )
    assert len(rows) == 1
    return rows[0]


@pytest.fixture
def team(server: Any, model_registry: Any) -> Dict[str, Any]:
    """A team as the app makes one, with a second admin and a member who
    joined by invitation (both written by the server, as acceptance does)."""
    creator, admin, member = (
        create_user(server),
        create_user(server),
        create_user(server),
    )
    made = TeamManager(requester_id=creator.id, model_registry=model_registry).create(
        name=f"srv {uuid.uuid4().hex[:8]}", description="a team"
    )
    root = UserTeamManager.as_root(model_registry)
    root.create(team_id=made.id, user_id=admin.id, role_id=env("ADMIN_ROLE_ID"))
    root.create(team_id=made.id, user_id=member.id, role_id=env("USER_ROLE_ID"))
    return {
        "id": str(made.id),
        "creator": str(creator.id),
        "admin": str(admin.id),
        "member": str(member.id),
    }


def test_an_admin_changes_a_member_who_joined_by_invitation(model_registry, team):
    member = _row(model_registry, team["member"], team["id"])

    _memberships(model_registry, team["admin"]).update(
        id=member.id, role_id=env("ADMIN_ROLE_ID")
    )

    assert str(_row(model_registry, team["member"], team["id"]).role_id) == env(
        "ADMIN_ROLE_ID"
    )


def test_an_admin_demotes_the_creator_while_another_admin_stays(model_registry, team):
    creator = _row(model_registry, team["creator"], team["id"])

    _memberships(model_registry, team["admin"]).update(
        id=creator.id, role_id=env("USER_ROLE_ID")
    )

    assert str(_row(model_registry, team["creator"], team["id"]).role_id) == env(
        "USER_ROLE_ID"
    )


def test_an_admin_removes_the_creator_while_another_admin_stays(model_registry, team):
    creator = _row(model_registry, team["creator"], team["id"])

    _memberships(model_registry, team["admin"]).delete(id=creator.id)

    assert (
        UserTeamManager.as_root(model_registry).list(
            user_id=team["creator"], team_id=team["id"]
        )
        == []
    )


@pytest.mark.parametrize("field", ["team_id", "user_id"])
def test_a_membership_keeps_its_team_and_member(server, model_registry, team, field):
    member = _row(model_registry, team["member"], team["id"])
    elsewhere = (
        str(
            TeamManager(requester_id=team["admin"], model_registry=model_registry)
            .create(name=f"else {uuid.uuid4().hex[:8]}", description="b")
            .id
        )
        if field == "team_id"
        else str(create_user(server).id)
    )

    with pytest.raises(HTTPException) as refused:
        _memberships(model_registry, team["admin"]).update(
            id=member.id, **{field: elsewhere}
        )

    assert refused.value.status_code == 422, refused.value.detail
    kept = _row(model_registry, team["member"], team["id"])
    assert str(getattr(kept, field)) == str(getattr(member, field))


def test_the_last_admin_is_neither_demoted_nor_removed(server, model_registry):
    creator = create_user(server)
    made = TeamManager(requester_id=creator.id, model_registry=model_registry).create(
        name=f"one {uuid.uuid4().hex[:8]}", description="c"
    )
    only = _row(model_registry, str(creator.id), str(made.id))
    root = UserTeamManager.as_root(model_registry)

    for change in (
        lambda: root.update(id=only.id, role_id=env("USER_ROLE_ID")),
        lambda: root.delete(id=only.id),
    ):
        with pytest.raises(HTTPException) as refused:
            change()
        assert refused.value.status_code == 409, refused.value.detail

    assert str(_row(model_registry, str(creator.id), str(made.id)).role_id) == env(
        "ADMIN_ROLE_ID"
    )

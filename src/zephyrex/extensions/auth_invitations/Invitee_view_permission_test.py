# SPDX-License-Identifier: AGPL-3.0-or-later
"""Who reads and changes an invitee row, on a real database.

An invitee row names a person invited to a team by their email. The
permission filter's rule for them was written for a table named "Invitees"
while the table is "invitees", so it never ran: the rows fell to the
generic owner and creator rules, which kept the invitee from their own
row (they are addressed by email; an admin writes the row) and the team's
other admins from theirs, and left the invitee answering through a write
they had no right to.

Now the rule runs. VIEW goes to the invitation's team admins, its creator
and the person the row names; EDIT and above to the admins and the
creator. A plain member and a sub-team member read none of them."""

import uuid
from typing import Any, Callable

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    InvitationManager,
    InviteeManager,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserTeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _invitees(model_registry: Any, requester_id: str) -> InviteeManager:
    return InviteeManager(requester_id=requester_id, model_registry=model_registry)


def _refused(action: Callable[[], Any]) -> None:
    with pytest.raises(HTTPException) as refused:
        action()
    assert refused.value.status_code == 404


class TestInviteeAccess(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    @pytest.fixture
    def world(self, server, model_registry):
        creator = create_user(server)
        team = create_team(server, creator.id, name=f"inv {uuid.uuid4().hex[:8]}")
        admin = create_user(server)
        add_user_to_team(server, admin.id, team.id, env("ADMIN_ROLE_ID"))
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        sub_member = create_user(server)
        sub_team = create_team(
            server, creator.id, name=f"sub {uuid.uuid4().hex[:8]}", parent_id=team.id
        )
        add_user_to_team(server, sub_member.id, sub_team.id, env("USER_ROLE_ID"))
        # The inviter picks the invited account (a direct invitation), which
        # it must be able to see: they share a team.
        invited = create_user(server)
        shared = create_team(server, creator.id, name=f"sh {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, invited.id, shared.id, env("USER_ROLE_ID"))
        invitation = InvitationManager(
            requester_id=creator.id, model_registry=model_registry
        ).create(team_id=team.id, role_id=env("USER_ROLE_ID"), user_id=invited.id)
        row = InviteeManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).list(invitation_id=invitation.id)[0]
        return {
            "creator": creator,
            "admin": admin,
            "member": member,
            "sub_member": sub_member,
            "invited": invited,
            "team": team,
            "invitation": invitation,
            "invitee_id": str(row.id),
        }

    @pytest.mark.parametrize("who", ["member", "sub_member"])
    def test_a_member_reads_no_invitee_row(self, model_registry, world, who):
        reader = world[who].id

        assert (
            _invitees(model_registry, reader).list(invitation_id=world["invitation"].id)
            == []
        )
        _refused(lambda: _invitees(model_registry, reader).get(id=world["invitee_id"]))

    @pytest.mark.parametrize("who", ["creator", "admin", "invited"])
    def test_the_admins_the_creator_and_the_invitee_read_it(
        self, model_registry, world, who
    ):
        rows = _invitees(model_registry, world[who].id).list(
            invitation_id=world["invitation"].id
        )

        assert [str(r.id) for r in rows] == [world["invitee_id"]]

    @pytest.mark.parametrize("who", ["member", "sub_member", "invited"])
    def test_only_the_admins_and_the_creator_change_it(
        self, model_registry, world, who
    ):
        _refused(
            lambda: _invitees(model_registry, world[who].id).update(
                id=world["invitee_id"], email="someone.else@example.com"
            )
        )

    def test_another_admin_of_the_team_changes_it(self, model_registry, world):
        changed = _invitees(model_registry, world["admin"].id).update(
            id=world["invitee_id"], declined_at=None
        )

        assert str(changed.id) == world["invitee_id"]

    def test_the_invitee_answers_their_own_invitation(self, model_registry, world):
        invited = world["invited"]
        code = (
            InvitationManager(
                requester_id=env("ROOT_ID"), model_registry=model_registry
            )
            .get(id=world["invitation"].id)
            .code
        )

        InvitationManager(
            requester_id=invited.id, model_registry=model_registry
        ).accept_invitation(code, invited.id)

        row = _invitees(model_registry, env("ROOT_ID")).get(id=world["invitee_id"])
        assert row.accepted_at is not None
        assert str(row.user_id) == str(invited.id)
        assert UserTeamManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).list(user_id=invited.id, team_id=world["team"].id)

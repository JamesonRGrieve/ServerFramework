# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a pending invitee reads of the inviting team, on a real database
(finding 6).

A pending invitation is not a membership. The invitee reads the invited
team's own row and their invitation, which the invite flow shows them
(the team's name, the role offered), and nothing else of the team: not its
parent teams, not its memberships, not its records. Before finding 6 the
permission filter's team set counted invitations as memberships, so an
invitee read all of those as a member would."""

import uuid
from typing import Any, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import InvitationManager
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth.team import TeamManager
from zephyrex.logic.BLL_Auth.user_team import UserTeamManager
from zephyrex.testing.factories import create_team, create_user


class TestInviteeReach(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _invited(self, server: Any, model_registry: Any) -> Tuple[Any, ...]:
        """An owner's team under a parent, and a stranger ROOT invited to it."""
        owner, invitee = create_user(server), create_user(server)
        parent = create_team(server, owner.id, name=f"parent {uuid.uuid4().hex[:8]}")
        team = create_team(
            server, owner.id, name=f"child {uuid.uuid4().hex[:8]}", parent_id=parent.id
        )
        invitation = InvitationManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).create(team_id=team.id, role_id=env("USER_ROLE_ID"), user_id=invitee.id)
        return owner, invitee, parent, team, invitation

    def test_the_invitee_reads_their_invitation_with_its_team(
        self, server, model_registry
    ):
        _, invitee, _, team, invitation = self._invited(server, model_registry)

        read = InvitationManager(
            requester_id=invitee.id, model_registry=model_registry
        ).get(id=invitation.id, include=["team"])

        assert read.team is not None and read.team.name == team.name

    def test_the_pending_list_names_the_team_and_the_role(self, server, model_registry):
        _, invitee, _, team, invitation = self._invited(server, model_registry)

        listed = server.get(
            "/v1/user/invitation", headers={"Authorization": f"Bearer {invitee.jwt}"}
        )

        assert listed.status_code == 200, listed.text
        (mine,) = [
            i
            for i in listed.json()["invitations"]
            if str(i["id"]) == str(invitation.id)
        ]
        assert mine["team"]["name"] == team.name
        assert mine["role"]["id"] == env("USER_ROLE_ID") and mine["role"]["name"]

    def test_the_invitee_reads_the_invited_team(self, server, model_registry):
        _, invitee, _, team, _ = self._invited(server, model_registry)

        read = TeamManager(requester_id=invitee.id, model_registry=model_registry).get(
            id=team.id
        )

        assert read.id == team.id

    def test_the_invitee_does_not_read_the_parent_team(self, server, model_registry):
        _, invitee, parent, _, _ = self._invited(server, model_registry)

        with pytest.raises(HTTPException) as refused:
            TeamManager(requester_id=invitee.id, model_registry=model_registry).get(
                id=parent.id
            )

        assert refused.value.status_code in (403, 404)

    def test_the_invitee_does_not_read_the_teams_memberships(
        self, server, model_registry
    ):
        owner, invitee, _, team, _ = self._invited(server, model_registry)

        listed = UserTeamManager(
            requester_id=invitee.id, model_registry=model_registry
        ).list(team_id=team.id)

        assert [m for m in listed if str(m.user_id) == str(owner.id)] == []

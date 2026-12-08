# SPDX-License-Identifier: AGPL-3.0-or-later
"""An invitation's code goes only to whoever may hand it out, and redeeming a
code never changes an existing member's role, on a real database.

A team invitation's code admits whoever presents it, at the invitation's
role. Every member of the team (and of its sub-teams) could read every
invitation to it, code included. Redeeming set an existing member's role to
the invitation's, so a plain member who read an admin invitation's code
could redeem it and become an admin.

The code is now shown only to those who may change the invitation (its
team's admins, its creator) and to the user it is addressed to; anyone else
sees the row with ``code`` blank. Only an invitation addressed to the user
sets an existing member's role; redeeming one by its code alone admits a
newcomer at its role but leaves a member's role as it was."""

import uuid
from typing import Any

from sqlalchemy import update as sa_update

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    InvitationManager,
    InviteeManager,
    InviteeModel,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserTeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _invitations(model_registry: Any, requester_id: str) -> InvitationManager:
    return InvitationManager(requester_id=requester_id, model_registry=model_registry)


def _root_code(model_registry: Any, invitation_id: str) -> str:
    return str(_invitations(model_registry, env("ROOT_ID")).get(id=invitation_id).code)


def _role(model_registry: Any, user_id: str, team_id: str) -> str:
    memberships = UserTeamManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).list(user_id=user_id, team_id=team_id)
    return str(memberships[0].role_id)


class TestInvitationCode(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _admin_invitation(self, server: Any, model_registry: Any) -> Any:
        owner = create_user(server)
        team = create_team(server, owner.id, name=f"code {uuid.uuid4().hex[:8]}")
        invitation = _invitations(model_registry, owner.id).create(
            team_id=team.id, role_id=env("ADMIN_ROLE_ID"), max_uses=5
        )
        return owner, team, invitation

    def test_a_plain_member_reads_the_invitation_without_its_code(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        theirs = _invitations(model_registry, member.id)

        seen = theirs.get(id=invitation.id)
        listed = [i for i in theirs.list(team_id=team.id) if i.id == invitation.id]

        assert seen.code is None
        assert len(listed) == 1 and listed[0].code is None
        assert _root_code(model_registry, invitation.id)

    def test_a_sub_team_member_reads_the_parent_invitation_without_its_code(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        below = create_user(server)
        create_team(server, below.id, name="below", parent_id=team.id)

        listed = [
            i
            for i in _invitations(model_registry, below.id).list(team_id=team.id)
            if i.id == invitation.id
        ]

        assert all(i.code is None for i in listed)

    def test_the_teams_admin_and_the_creator_read_the_code(
        self, server, model_registry
    ):
        owner, team, invitation = self._admin_invitation(server, model_registry)
        admin = create_user(server)
        add_user_to_team(server, admin.id, team.id, env("ADMIN_ROLE_ID"))
        code = _root_code(model_registry, invitation.id)

        assert _invitations(model_registry, owner.id).get(id=invitation.id).code == code
        assert _invitations(model_registry, admin.id).get(id=invitation.id).code == code

    def test_a_member_redeeming_an_admin_code_keeps_their_role(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        code = _root_code(model_registry, invitation.id)

        _invitations(model_registry, member.id).accept_invitation(code, member.id)

        assert _role(model_registry, member.id, team.id) == env("USER_ROLE_ID")

    def test_an_admin_redeeming_a_member_code_keeps_their_role(
        self, server, model_registry
    ):
        owner = create_user(server)
        team = create_team(server, owner.id, name=f"code {uuid.uuid4().hex[:8]}")
        admin = create_user(server)
        add_user_to_team(server, admin.id, team.id, env("ADMIN_ROLE_ID"))
        invitation = _invitations(model_registry, owner.id).create(
            team_id=team.id, role_id=env("USER_ROLE_ID"), max_uses=5
        )
        code = _root_code(model_registry, invitation.id)

        _invitations(model_registry, admin.id).accept_invitation(code, admin.id)

        assert _role(model_registry, admin.id, team.id) == env("ADMIN_ROLE_ID")

    def test_a_newcomer_redeeming_a_code_joins_at_its_role(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        newcomer = create_user(server)
        code = _root_code(model_registry, invitation.id)

        _invitations(model_registry, newcomer.id).accept_invitation(code, newcomer.id)

        assert _role(model_registry, newcomer.id, team.id) == env("ADMIN_ROLE_ID")

    def test_an_invitation_included_through_an_invitee_carries_no_code(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        # An invitee row the member reads (they created it) on an invitation
        # neither addressed to them nor theirs to hand out: the included
        # invitation must come without its code.
        InviteeDB = InviteeModel.DB(model_registry.DB.manager.Base)
        row = InviteeDB.create(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            return_type="dict",
            invitation_id=invitation.id,
            email=f"inc_{uuid.uuid4().hex[:8]}@example.com",
        )
        session = model_registry.DB.session()
        try:
            session.execute(
                sa_update(InviteeDB)
                .where(InviteeDB.id == row["id"])
                .values(created_by_user_id=member.id)
            )
            session.commit()
        finally:
            session.close()

        rows = InviteeManager(
            requester_id=member.id, model_registry=model_registry
        ).list(invitation_id=invitation.id, include=["invitation"])

        assert rows, "the member reads the invitee row"
        assert all(row.invitation is not None for row in rows)
        assert all(row.invitation.code is None for row in rows)

    def test_graphql_gives_a_member_no_code(self, server, model_registry):
        _, team, invitation = self._admin_invitation(server, model_registry)
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))

        answer = server.post(
            "/graphql",
            json={"query": "{ invitations(limit: 500) { id code } }"},
            headers={"Authorization": f"Bearer {member.jwt}"},
        )

        assert answer.status_code == 200, answer.text
        body = answer.json()
        assert not body.get("errors"), body
        mine = [i for i in body["data"]["invitations"] if i["id"] == str(invitation.id)]
        assert len(mine) == 1
        assert mine[0]["code"] is None

    def test_the_user_an_invitation_is_addressed_to_reads_its_code(
        self, server, model_registry
    ):
        owner = create_user(server)
        invitee = create_user(server)
        team = create_team(server, owner.id, name=f"to {uuid.uuid4().hex[:8]}")
        shared = create_team(server, owner.id, name=f"shared {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, invitee.id, shared.id, env("USER_ROLE_ID"))
        invitation = _invitations(model_registry, owner.id).create(
            team_id=team.id, role_id=env("USER_ROLE_ID"), user_id=invitee.id
        )
        code = _root_code(model_registry, invitation.id)

        seen = _invitations(model_registry, invitee.id).get(id=invitation.id)

        assert code and seen.code == code

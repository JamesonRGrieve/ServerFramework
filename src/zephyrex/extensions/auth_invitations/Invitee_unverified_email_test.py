# SPDX-License-Identifier: AGPL-3.0-or-later
"""An account whose email matches an invitation's address is not its invitee.

The framework does not verify account emails: in open registration anyone
can create an account with any address. An invitation addressed to an
email before that address had an account is redeemed by its code, which
went to the address; an account that merely carries the address is not
trusted as the invitee. It is not shown the invitation as pending (the
team, the role, the inviter), it does not answer the address's invitee
row, and redeeming the code does not count as addressed to it, so an
existing member keeps their role."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    APP_LEVEL_NEEDS_A_USER,
    InvitationManager,
    InviteeManager,
    _pending_invitations_for_user,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserTeamManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _root_invitees(model_registry: Any, **kw: Any) -> Any:
    return InviteeManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).list(**kw)


class TestUnverifiedEmail(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _addressed_before_the_account(
        self, server: Any, model_registry: Any, role_id: str
    ) -> Any:
        """An invitation to a team, addressed to an email no account has
        yet; then an account registers that email."""
        creator = create_user(server)
        team = create_team(server, creator.id, name=f"unv {uuid.uuid4().hex[:8]}")
        invitations = InvitationManager(
            requester_id=creator.id, model_registry=model_registry
        )
        invitation = invitations.create(team_id=team.id, role_id=role_id, max_uses=5)
        email = f"unv_{uuid.uuid4().hex[:10]}@example.com"
        invitations.add_invitee(invitation.id, email=email)
        holder = create_user(server, email=email)
        code = (
            InvitationManager(
                requester_id=env("ROOT_ID"), model_registry=model_registry
            )
            .get(id=invitation.id)
            .code
        )
        return team, invitation, holder, code

    def test_the_account_reads_no_invitee_row(self, server, model_registry):
        _, invitation, holder, _ = self._addressed_before_the_account(
            server, model_registry, env("USER_ROLE_ID")
        )

        assert (
            InviteeManager(requester_id=holder.id, model_registry=model_registry).list(
                invitation_id=invitation.id
            )
            == []
        )

    def test_the_invitation_is_not_pending_for_the_account(
        self, server, model_registry
    ):
        _, invitation, holder, _ = self._addressed_before_the_account(
            server, model_registry, env("USER_ROLE_ID")
        )

        pending = _pending_invitations_for_user(holder.id, holder.email, model_registry)

        assert [p for p in pending if str(p["id"]) == str(invitation.id)] == []

    def test_redeeming_the_code_is_not_addressed_to_the_account(
        self, server, model_registry
    ):
        team, invitation, holder, code = self._addressed_before_the_account(
            server, model_registry, env("ADMIN_ROLE_ID")
        )
        add_user_to_team(server, holder.id, team.id, env("USER_ROLE_ID"))

        InvitationManager(
            requester_id=holder.id, model_registry=model_registry
        ).accept_invitation(code, holder.id)

        memberships = UserTeamManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).list(user_id=holder.id, team_id=team.id)
        assert [str(m.role_id) for m in memberships] == [env("USER_ROLE_ID")]
        rows = _root_invitees(model_registry, invitation_id=invitation.id)
        # The address's row is left as it is; the acceptance is a row of the
        # account's own, which records the use it took.
        address = [r for r in rows if r.user_id is None]
        assert len(address) == 1 and address[0].accepted_at is None
        own = [r for r in rows if str(r.user_id or "") == str(holder.id)]
        assert len(own) == 1 and own[0].accepted_at is not None and own[0].took_use

    def test_declining_does_not_answer_the_address(self, server, model_registry):
        _, invitation, holder, code = self._addressed_before_the_account(
            server, model_registry, env("USER_ROLE_ID")
        )

        InviteeManager(
            requester_id=holder.id, model_registry=model_registry
        ).decline_invitation(code)

        row = _root_invitees(model_registry, invitation_id=invitation.id)[0]
        assert row.user_id is None and row.declined_at is None

    def test_an_account_registered_before_the_invitation_is_not_bound(
        self, server, model_registry
    ):
        creator = create_user(server)
        team = create_team(server, creator.id, name=f"pre {uuid.uuid4().hex[:8]}")
        holder = create_user(server)
        invitations = InvitationManager(
            requester_id=creator.id, model_registry=model_registry
        )
        invitation = invitations.create(
            team_id=team.id, role_id=env("ADMIN_ROLE_ID"), max_uses=5
        )

        invitations.add_invitee(invitation.id, email=holder.email)

        row = _root_invitees(model_registry, invitation_id=invitation.id)[0]
        assert row.user_id is None
        assert (
            InviteeManager(requester_id=holder.id, model_registry=model_registry).list(
                invitation_id=invitation.id
            )
            == []
        )
        pending = _pending_invitations_for_user(holder.id, holder.email, model_registry)
        assert [p for p in pending if str(p["id"]) == str(invitation.id)] == []

    def test_an_address_cannot_be_added_to_an_app_level_invitation(
        self, server, model_registry
    ):
        creator = create_user(server)
        user = create_user(server)
        shared = create_team(server, creator.id, name=f"app {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, user.id, shared.id, env("USER_ROLE_ID"))
        invitations = InvitationManager(
            requester_id=creator.id, model_registry=model_registry
        )
        # Named for a user, it is answerable, and is made as before.
        invitation = invitations.create(user_id=user.id)
        assert invitation.code is None

        with pytest.raises(HTTPException) as refused:
            invitations.add_invitee(
                invitation.id, email=f"app_{uuid.uuid4().hex[:8]}@example.com"
            )

        assert refused.value.status_code == 422
        assert refused.value.detail == APP_LEVEL_NEEDS_A_USER

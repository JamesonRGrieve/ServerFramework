# SPDX-License-Identifier: AGPL-3.0-or-later
"""An account whose email is proved its owner's is its address's invitee (#94).

``users.email_verified_at`` records that the account's current email was
proved (a vouching sign-on, a magic link, a redeemed verify link; see
``logic/BLL_Auth/email_verified.py``). Once it is, an invitation addressed
to that email is addressed to the account, as a row naming it is: the
invitation is pending for it, it answers the address's row by its id or by
the code, accepting or declining it, and the acceptance sets an existing
member's role. Only the current address counts: a proof is cleared when
the email changes, and an account proved for another address is no one's
invitee here. Without a proof nothing changes (Invitee_unverified_email_test).
"""

import uuid
from typing import Any, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    APP_LEVEL_NEEDS_A_USER,
    InvitationManager,
    InvitationModel,
    InviteeManager,
    _apply_to_user,
    _lookup_by_code,
    _pending_invitations_for_user,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager, UserTeamManager
from zephyrex.logic.BLL_Auth.email_verified import mark_email_verified
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _root_invitees(model_registry: Any, **kw: Any) -> Any:
    return InviteeManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).list(**kw)


def _pending_ids(holder: Any, model_registry: Any, email: Any = None) -> Any:
    return {
        str(p["id"])
        for p in _pending_invitations_for_user(
            holder.id, email or holder.email, model_registry
        )
    }


class TestVerifiedEmail(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _addressed(
        self, server: Any, model_registry: Any, role_id: str, verified: bool = True
    ) -> Tuple[Any, Any, Any, str]:
        """An invitation to a team addressed to an email; an account holds
        that email and (``verified``) has proved it."""
        creator = create_user(server)
        team = create_team(server, creator.id, name=f"ver {uuid.uuid4().hex[:8]}")
        invitations = InvitationManager(
            requester_id=creator.id, model_registry=model_registry
        )
        invitation = invitations.create(team_id=team.id, role_id=role_id, max_uses=5)
        email = f"ver_{uuid.uuid4().hex[:10]}@example.com"
        invitations.add_invitee(invitation.id, email=email)
        holder = create_user(server, email=email)
        if verified:
            assert mark_email_verified(holder.id, holder.email, model_registry)
        code = (
            InvitationManager(
                requester_id=env("ROOT_ID"), model_registry=model_registry
            )
            .get(id=invitation.id)
            .code
        )
        return team, invitation, holder, code

    def _address_row(self, model_registry: Any, invitation: Any) -> Any:
        rows = _root_invitees(model_registry, invitation_id=invitation.id)
        assert len(rows) == 1, rows
        return rows[0]

    def test_the_invitation_is_pending_for_the_account(self, server, model_registry):
        _, invitation, holder, _ = self._addressed(
            server, model_registry, env("USER_ROLE_ID")
        )

        assert str(invitation.id) in _pending_ids(holder, model_registry)

    def test_the_account_accepts_the_address_row_by_its_id(
        self, server, model_registry
    ):
        team, invitation, holder, _ = self._addressed(
            server, model_registry, env("USER_ROLE_ID")
        )
        row = self._address_row(model_registry, invitation)

        answer = InvitationManager(
            requester_id=holder.id, model_registry=model_registry
        ).patch_invitation_unified(
            InvitationModel.Patch(invitee_id=str(row.id)), holder.id
        )

        assert answer["success"] is True
        row = self._address_row(model_registry, invitation)
        assert str(row.user_id) == str(holder.id) and row.accepted_at is not None
        memberships = UserTeamManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).list(user_id=holder.id, team_id=team.id)
        assert [str(m.role_id) for m in memberships] == [env("USER_ROLE_ID")]

    def test_redeeming_the_code_takes_the_address_row(self, server, model_registry):
        team, invitation, holder, code = self._addressed(
            server, model_registry, env("ADMIN_ROLE_ID")
        )
        add_user_to_team(server, holder.id, team.id, env("USER_ROLE_ID"))

        InvitationManager(
            requester_id=holder.id, model_registry=model_registry
        ).accept_invitation(code, holder.id)

        # Addressed to them, so the invitation sets the role they hold.
        memberships = UserTeamManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).list(user_id=holder.id, team_id=team.id)
        assert [str(m.role_id) for m in memberships] == [env("ADMIN_ROLE_ID")]
        row = self._address_row(model_registry, invitation)
        assert str(row.user_id) == str(holder.id)
        assert row.accepted_at is not None and row.took_use

    def test_declining_by_the_code_answers_the_address(self, server, model_registry):
        _, invitation, holder, code = self._addressed(
            server, model_registry, env("USER_ROLE_ID")
        )

        InviteeManager(
            requester_id=holder.id, model_registry=model_registry
        ).decline_invitation(code)

        row = self._address_row(model_registry, invitation)
        assert str(row.user_id) == str(holder.id) and row.declined_at is not None

    def test_applying_at_sign_in_takes_the_address_row(self, server, model_registry):
        team, invitation, holder, code = self._addressed(
            server, model_registry, env("USER_ROLE_ID")
        )

        _apply_to_user(_lookup_by_code(code, model_registry), holder.id, model_registry)

        row = self._address_row(model_registry, invitation)
        assert str(row.user_id) == str(holder.id) and row.accepted_at is not None
        memberships = UserTeamManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).list(user_id=holder.id, team_id=team.id)
        assert [str(m.role_id) for m in memberships] == [env("USER_ROLE_ID")]

    def test_an_unproved_email_is_still_no_ones(self, server, model_registry):
        _, invitation, holder, _ = self._addressed(
            server, model_registry, env("USER_ROLE_ID"), verified=False
        )

        assert str(invitation.id) not in _pending_ids(holder, model_registry)

    def test_a_proof_is_lost_with_the_address(self, server, model_registry):
        _, invitation, holder, _ = self._addressed(
            server, model_registry, env("USER_ROLE_ID")
        )
        moved = f"moved_{uuid.uuid4().hex[:8]}@example.com"
        UserManager(requester_id=holder.id, model_registry=model_registry).update(
            id=holder.id, email=moved
        )

        assert str(invitation.id) not in _pending_ids(holder, model_registry, moved)
        # Asked with the old address, which the account no longer holds.
        assert str(invitation.id) not in _pending_ids(holder, model_registry)
        # Proving the new address does not claim the old one's row.
        assert mark_email_verified(holder.id, moved, model_registry)
        assert str(invitation.id) not in _pending_ids(holder, model_registry, moved)

    def test_the_code_stays_with_those_the_invitation_names(
        self, server, model_registry
    ):
        """The verified holder answers the address row by its id; the code,
        which admits whoever holds it, is not theirs to pass on."""
        _, invitation, holder, code = self._addressed(
            server, model_registry, env("USER_ROLE_ID")
        )

        listed = server.get(
            "/v1/user/invitation", headers={"Authorization": f"Bearer {holder.jwt}"}
        )
        assert listed.status_code == 200, listed.text
        mine = [
            i
            for i in listed.json()["invitations"]
            if str(i["id"]) == str(invitation.id)
        ]
        assert len(mine) == 1 and mine[0].get("code") is None
        try:
            read = InvitationManager(
                requester_id=holder.id, model_registry=model_registry
            ).get(id=invitation.id)
        except HTTPException as refused:
            assert refused.status_code in (403, 404)
        else:
            assert read.code is None
        assert code

        row = self._address_row(model_registry, invitation)
        answer = InvitationManager(
            requester_id=holder.id, model_registry=model_registry
        ).patch_invitation_unified(
            InvitationModel.Patch(invitee_id=str(row.id)), holder.id
        )

        assert answer["success"] is True
        assert self._address_row(model_registry, invitation).accepted_at is not None

    def test_a_proved_address_is_not_invited_to_the_app(self, server, model_registry):
        """An app-level invitation names its user: an address, even one an
        account has proved, cannot be added to it (a capability of its own,
        not part of vouching; Zephyrex Server, 2026-12-09)."""
        creator = create_user(server)
        named = create_user(server)
        shared = create_team(server, creator.id, name=f"app {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, named.id, shared.id, env("USER_ROLE_ID"))
        holder = create_user(server, email=f"apv_{uuid.uuid4().hex[:10]}@example.com")
        assert mark_email_verified(holder.id, holder.email, model_registry)
        invitations = InvitationManager(
            requester_id=creator.id, model_registry=model_registry
        )
        invitation = invitations.create(user_id=named.id)

        with pytest.raises(HTTPException) as refused:
            invitations.add_invitee(invitation.id, email=holder.email)

        assert refused.value.status_code == 422
        assert refused.value.detail == APP_LEVEL_NEEDS_A_USER
        assert "verif" not in APP_LEVEL_NEEDS_A_USER

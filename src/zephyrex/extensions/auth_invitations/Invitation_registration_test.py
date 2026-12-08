# SPDX-License-Identifier: AGPL-3.0-or-later
"""Registration applies an invitation only to its addressee or by its code,
within its uses, on a real database.

``UserManager.register`` (no sign-in) takes an ``invitation_id`` or an
``invitation_code`` and the invitations extension joined the new account to
the team at the invitation's role. By id it asked for no code and did not
check that the registering email was the one invited, so anyone holding an
invitation's id (every member of the team reads it) could register accounts
at its role, an admin's included. By code it did not check ``max_uses``.

Now an id applies only to the user it is addressed to (by user, never by
an unverified email), and a code applies
within its uses, which an acceptance takes in one conditional UPDATE. Open
registration still creates the account when its invitation does not apply;
invite-only registration refuses every self-registration, invitation or
not."""

import uuid
from typing import Any, Callable, Dict, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import InvitationManager
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager, UserModel, UserTeamManager
from zephyrex.testing.factories import TEST_PASSWORD, create_team, create_user


def _email() -> str:
    return f"reg_{uuid.uuid4().hex[:10]}@example.com"


def _register(model_registry: Any, email: str, **invitation: str) -> Any:
    data: Dict[str, Any] = {
        "email": email,
        "username": f"reg_{uuid.uuid4().hex[:10]}",
        "display_name": "Registering",
        "password": TEST_PASSWORD,
        **invitation,
    }
    return UserManager.register(data, model_registry)


def _memberships(model_registry: Any, user_id: str, team_id: str) -> List[Any]:
    found: List[Any] = UserTeamManager(
        requester_id=env("ROOT_ID"), model_registry=model_registry
    ).list(user_id=user_id, team_id=team_id)
    return found


def _account(model_registry: Any, email: str) -> List[Any]:
    found: List[Any] = UserModel.DB(model_registry.DB.manager.Base).list(
        requester_id=env("ROOT_ID"), model_registry=model_registry, email=email
    )
    return found


class TestInvitationRegistration(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _invitation(self, server: Any, model_registry: Any, **kw: Any) -> Any:
        owner = create_user(server)
        team = create_team(server, owner.id, name=f"reg {uuid.uuid4().hex[:8]}")
        invitation = InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(team_id=team.id, role_id=env("ADMIN_ROLE_ID"), **kw)
        code = (
            InvitationManager(
                requester_id=env("ROOT_ID"), model_registry=model_registry
            )
            .get(id=invitation.id)
            .code
        )
        return owner, team, invitation, code

    def test_an_id_not_addressed_to_the_registrant_admits_no_one(
        self, server, model_registry
    ):
        _, team, invitation, _ = self._invitation(server, model_registry, max_uses=5)

        user = _register(model_registry, _email(), invitation_id=invitation.id)

        assert _memberships(model_registry, user.id, team.id) == []

    def test_an_id_addressed_to_the_registrants_unverified_email_admits_no_one(
        self, server, model_registry
    ):
        owner, team, invitation, _ = self._invitation(
            server, model_registry, max_uses=5
        )
        email = _email()
        InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        ).add_invitee(invitation.id, email=email)

        user = _register(model_registry, email, invitation_id=invitation.id)

        # The registering email is not verified: the address row does not
        # make the registrant its invitee, and an id alone admits no one.
        assert _memberships(model_registry, user.id, team.id) == []

    def test_a_code_admits_only_as_many_as_its_uses(self, server, model_registry):
        _, team, invitation, code = self._invitation(server, model_registry, max_uses=1)

        first = _register(model_registry, _email(), invitation_code=code)
        second = _register(model_registry, _email(), invitation_code=code)

        assert len(_memberships(model_registry, first.id, team.id)) == 1
        assert _memberships(model_registry, second.id, team.id) == []
        assert (
            InvitationManager(
                requester_id=env("ROOT_ID"), model_registry=model_registry
            )
            .get(id=invitation.id)
            .uses
            == 1
        )

    def test_two_signed_in_redemptions_of_a_last_use_admit_one(
        self, server, model_registry
    ):
        _, team, invitation, code = self._invitation(server, model_registry, max_uses=1)
        one, two = create_user(server), create_user(server)
        outcomes = []
        for user in (one, two):
            try:
                InvitationManager(
                    requester_id=user.id, model_registry=model_registry
                ).accept_invitation(code, user.id)
                outcomes.append("joined")
            except HTTPException as refused:
                outcomes.append(refused.status_code)

        assert outcomes == ["joined", 410]
        assert len(_memberships(model_registry, one.id, team.id)) == 1
        assert _memberships(model_registry, two.id, team.id) == []

    def test_invite_only_registration_refuses_even_with_a_valid_code(
        self, server, model_registry, set_env: Callable[[str, str], None]
    ):
        _, _, _, code = self._invitation(server, model_registry, max_uses=5)
        set_env("REGISTRATION_MODE", "invite")
        email = _email()

        with pytest.raises(HTTPException) as refused:
            _register(model_registry, email, invitation_code=code)

        assert refused.value.status_code == 403
        assert _account(model_registry, email) == []

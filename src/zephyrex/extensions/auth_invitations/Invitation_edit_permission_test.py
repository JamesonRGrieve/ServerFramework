# SPDX-License-Identifier: AGPL-3.0-or-later
"""Changing a team invitation takes the team's admin, on a real database.

The permission filter's branch for ``invitations`` answered every level with
the VIEW rule: a member of the team (or of one of its sub-teams), the
creator of a public invitation, or an invitee. Only a ``role_id`` change
asked TeamAuthority. So a plain member could set an admin invitation's
``code`` to one they chose, lift its ``max_uses`` and push out its
``expires_at``, then redeem it. EDIT and above now take a live admin-role
membership in the invitation's team, or being its creator; an invitee
row's EDIT the same."""

import uuid
from typing import Any, Callable

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_invitations.BLL_Invitations import InvitationManager
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _refused(action: Callable[[], Any]) -> None:
    with pytest.raises(HTTPException) as refused:
        action()
    assert refused.value.status_code == 404


class TestInvitationEditPermission(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _admin_invitation(self, server: Any, model_registry: Any) -> Any:
        owner = create_user(server)
        team = create_team(server, owner.id, name=f"invite {uuid.uuid4().hex[:8]}")
        invitation = InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(team_id=team.id, role_id=env("ADMIN_ROLE_ID"), max_uses=1)
        return owner, team, invitation

    def _as_root(self, model_registry: Any, invitation_id: str) -> Any:
        return InvitationManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).get(id=invitation_id)

    def test_a_plain_member_cannot_rewrite_an_admin_invitation(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        member = create_user(server)
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        theirs = InvitationManager(
            requester_id=member.id, model_registry=model_registry
        )

        _refused(
            lambda: theirs.update(
                invitation.id, code="ChosenByAMember01", max_uses=1000
            )
        )

        kept = self._as_root(model_registry, invitation.id)
        assert kept.code == invitation.code
        assert kept.max_uses == 1

    def test_a_sub_team_member_cannot_rewrite_the_parent_invitation(
        self, server, model_registry
    ):
        _, team, invitation = self._admin_invitation(server, model_registry)
        below = create_user(server)
        create_team(server, below.id, name="below", parent_id=team.id)
        theirs = InvitationManager(requester_id=below.id, model_registry=model_registry)

        _refused(lambda: theirs.update(invitation.id, code="ChosenByAMember02"))

        assert self._as_root(model_registry, invitation.id).code == invitation.code

    def test_an_admin_of_the_team_changes_its_invitation(self, server, model_registry):
        owner, _, invitation = self._admin_invitation(server, model_registry)

        InvitationManager(requester_id=owner.id, model_registry=model_registry).update(
            invitation.id, max_uses=5
        )

        assert self._as_root(model_registry, invitation.id).max_uses == 5

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A soft-deleted row never counts, in the identity reads that run as ROOT.

A read as ROOT sees soft-deleted rows. Three of them acted on one (SF Data's
ROOT-tombstone sweep):

- the one-time-token resolver (magic links, device pairing): a deleted but
  unused token still signed in;
- a pairing read by id (its status, and the SSE stream): a deleted approved
  pairing still handed its session to the binding holder, and its session
  was read even when deleted;
- an invitation's use count: a deleted acceptance still used it up.

No route deletes an unused token today (neither manager serves CRUD), and an
account's erasure wipes a token's fingerprint before deleting it; a pairing
approved by an account that is then erased is soft-deleted as it stands."""

from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing import (
    DevicePairingManager,
    DevicePairingRequestModel,
)
from zephyrex.extensions.auth_device_pairing.EXT_Auth_DevicePairing import (
    EXT_Auth_DevicePairing,
)
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    InvitationManager,
    InviteeModel,
    _assert_redeemable,
)
from zephyrex.extensions.auth_invitations.EXT_Invitations import (
    AuthInvitationsExtension,
)
from zephyrex.extensions.auth_magic_link.BLL_Auth_MagicLink import (
    AuthMagicLinkTokenModel,
    MagicLinkManager,
    clear_send_listeners,
    register_send_listener,
)
from zephyrex.extensions.auth_magic_link.EXT_Auth_MagicLink import (
    EXT_Auth_MagicLink,
)
from zephyrex.lib.Environment import env
from zephyrex.extensions.auth_session.BLL_Session import SessionModel
from zephyrex.logic.BLL_Auth import InvalidGrantError
from zephyrex.testing.factories import create_team, create_user


def _soft_delete(model_registry: Any, model: Any, row_id: Any) -> None:
    DB = model.DB(model_registry.DB.manager.Base)
    DB.delete(requester_id=env("ROOT_ID"), model_registry=model_registry, id=row_id)


def _raw_token(payload: str) -> str:
    return payload.split("?token=", 1)[1] if "?token=" in payload else payload


@pytest.fixture
def inbox() -> Iterator[List[Dict[str, str]]]:
    sent: List[Dict[str, str]] = []

    def listener(email: str, magic_link_url: str, raw_token: str) -> None:
        sent.append({"email": email, "raw_token": raw_token})

    clear_send_listeners()
    register_send_listener(listener)
    yield sent
    clear_send_listeners()


@pytest.mark.security
class TestMagicLinkTokens(ExtensionServerMixin):
    extension_class = EXT_Auth_MagicLink

    def test_a_deleted_unused_token_does_not_sign_in(
        self, model_registry, inbox, admin_a
    ):
        manager = MagicLinkManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        )
        manager.request_magic_link(email=admin_a.email)
        (sent,) = inbox
        TokenDB = AuthMagicLinkTokenModel.DB(model_registry.DB.manager.Base)
        (row,) = TokenDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[
                TokenDB.requested_email == admin_a.email,
                TokenDB.is_used == False,  # noqa: E712
                TokenDB.deleted_at.is_(None),
            ],
            return_type="dto",
            override_dto=AuthMagicLinkTokenModel,
        )
        _soft_delete(model_registry, AuthMagicLinkTokenModel, row.id)

        with pytest.raises(InvalidGrantError):
            manager.verify_magic_link(token=sent["raw_token"], email=admin_a.email)


@pytest.mark.security
class TestPairingRequests(ExtensionServerMixin):
    extension_class = EXT_Auth_DevicePairing

    def _manager(self, model_registry: Any) -> DevicePairingManager:
        return DevicePairingManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        )

    def test_a_deleted_unused_pairing_token_is_not_approved(
        self, model_registry, admin_a
    ):
        manager = self._manager(model_registry)
        pairing = manager.request_pairing(device_type="mobile")
        _soft_delete(model_registry, DevicePairingRequestModel, pairing.pairing_id)

        with pytest.raises(InvalidGrantError):
            manager.approve_pairing(
                token=_raw_token(pairing.qr_payload), approver_user_id=admin_a.id
            )

    def test_a_deleted_approved_pairing_delivers_no_session(
        self, model_registry, admin_a
    ):
        manager = self._manager(model_registry)
        pairing = manager.request_pairing(device_type="mobile")
        manager.approve_pairing(
            token=_raw_token(pairing.qr_payload), approver_user_id=admin_a.id
        )
        _soft_delete(model_registry, DevicePairingRequestModel, pairing.pairing_id)

        with pytest.raises(HTTPException) as refused:
            manager.get_status(pairing.pairing_id, pairing.binding)
        assert refused.value.status_code == 404

    def test_an_approved_pairing_whose_session_is_deleted_delivers_none(
        self, model_registry, admin_a
    ):
        manager = self._manager(model_registry)
        pairing = manager.request_pairing(device_type="mobile")
        manager.approve_pairing(
            token=_raw_token(pairing.qr_payload), approver_user_id=admin_a.id
        )
        DB = DevicePairingRequestModel.DB(model_registry.DB.manager.Base)
        (row,) = DB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[DB.id == pairing.pairing_id],
            return_type="dto",
            override_dto=DevicePairingRequestModel,
        )
        assert row.pending_session_id
        _soft_delete(model_registry, SessionModel, row.pending_session_id)

        status = manager.get_status(pairing.pairing_id, pairing.binding)
        assert status.token is None
        assert status.user_id is None


@pytest.mark.security
class TestInvitationUses(ExtensionServerMixin):
    extension_class = AuthInvitationsExtension

    def _accepted(self, model_registry: Any, invitation: Any, email: str) -> Any:
        InviteeDB = InviteeModel.DB(model_registry.DB.manager.Base)
        return InviteeDB.create(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            invitation_id=invitation.id,
            email=email,
            accepted_at=datetime.now(timezone.utc),
            return_type="dto",
            override_dto=InviteeModel,
        )

    def test_a_deleted_acceptance_does_not_use_up_the_invitation(
        self, server, model_registry
    ):
        owner = create_user(server)
        team = create_team(server, owner.id, name="tombstone uses")
        invitation = InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(team_id=team.id, role_id=env("USER_ROLE_ID"), max_uses=1)

        accepted = self._accepted(model_registry, invitation, "first@example.com")
        with pytest.raises(HTTPException) as spent:
            _assert_redeemable(invitation, model_registry)
        assert spent.value.status_code == 410

        _soft_delete(model_registry, InviteeModel, accepted.id)
        _assert_redeemable(invitation, model_registry)  # one use left again

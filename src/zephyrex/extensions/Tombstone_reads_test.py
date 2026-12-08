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
from sqlalchemy import update as sa_update

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing import (
    DevicePairingManager,
    DevicePairingRequestModel,
)
from zephyrex.extensions.auth_device_pairing.EXT_Auth_DevicePairing import (
    EXT_Auth_DevicePairing,
)
from zephyrex.extensions.auth_invitations import BLL_Invitations as bll
from zephyrex.extensions.auth_invitations.BLL_Invitations import (
    InvitationManager,
    InviteeManager,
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


def _restore(model_registry: Any, model: Any, row_id: Any) -> None:
    """Undelete a row in place (an admin's restore)."""
    DB = model.DB(model_registry.DB.manager.Base)
    session = model_registry.DB.session()
    try:
        session.execute(
            sa_update(DB).where(DB.id == str(row_id)).values(deleted_at=None)
        )
        session.commit()
    finally:
        session.close()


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
    """An invitation's uses are a counter an acceptance takes atomically
    (``invitations.uses``); deleting the acceptance gives its use back, once,
    and only if it took one."""

    extension_class = AuthInvitationsExtension

    def _invitation(self, server: Any, model_registry: Any) -> Any:
        owner = create_user(server)
        team = create_team(server, owner.id, name="tombstone uses")
        invitation = InvitationManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(team_id=team.id, role_id=env("USER_ROLE_ID"), max_uses=1)
        return owner, invitation

    def _now(self, model_registry: Any, invitation_id: str) -> Any:
        return InvitationManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ).get(id=invitation_id)

    def _redeem(self, server: Any, model_registry: Any, invitation_id: str) -> Any:
        """A newcomer redeems the code; their acceptance row."""
        code = self._now(model_registry, invitation_id).code
        newcomer = create_user(server)
        InviteeManager(
            requester_id=newcomer.id, model_registry=model_registry
        ).accept_invitation(code, newcomer.id)
        rows = InviteeManager.as_root(model_registry).list(
            invitation_id=invitation_id, user_id=newcomer.id
        )
        assert len(rows) == 1
        return rows[0]

    def _spent(self, model_registry: Any, invitation_id: str) -> bool:
        try:
            _assert_redeemable(self._now(model_registry, invitation_id), model_registry)
        except HTTPException as refused:
            assert refused.status_code == 410
            return True
        return False

    def test_a_deleted_acceptance_does_not_use_up_the_invitation(
        self, server, model_registry
    ):
        _, invitation = self._invitation(server, model_registry)
        accepted = self._redeem(server, model_registry, invitation.id)
        assert self._spent(model_registry, invitation.id)

        InviteeManager.as_root(model_registry).delete(accepted.id)
        assert not self._spent(model_registry, invitation.id)  # one use left again

    def test_a_use_comes_back_only_once(self, server, model_registry):
        _, invitation = self._invitation(server, model_registry)
        accepted = self._redeem(server, model_registry, invitation.id)
        theirs = InviteeManager.as_root(model_registry)
        theirs.delete(accepted.id)
        assert self._now(model_registry, invitation.id).uses == 0

        # The use is taken again; a second delete of the same row, after it
        # is restored, gives nothing back.
        self._redeem(server, model_registry, invitation.id)
        _restore(model_registry, InviteeModel, accepted.id)
        theirs.delete(accepted.id)
        assert self._now(model_registry, invitation.id).uses == 1
        assert self._spent(model_registry, invitation.id)

    def test_deleting_a_row_that_took_no_use_gives_none_back(
        self, server, model_registry
    ):
        owner, invitation = self._invitation(server, model_registry)
        theirs = InviteeManager(requester_id=owner.id, model_registry=model_registry)
        addressed = theirs.create(
            invitation_id=invitation.id, email="addressed@example.com"
        )
        self._redeem(server, model_registry, invitation.id)

        theirs.delete(addressed.id)
        assert self._now(model_registry, invitation.id).uses == 1
        assert self._spent(model_registry, invitation.id)

    def test_the_acceptor_cannot_free_the_use(self, server, model_registry):
        _, invitation = self._invitation(server, model_registry)
        accepted = self._redeem(server, model_registry, invitation.id)
        acceptor = str(accepted.user_id)

        try:
            InviteeManager(requester_id=acceptor, model_registry=model_registry).delete(
                accepted.id
            )
        except HTTPException as refused:
            assert refused.status_code in (403, 404)
        assert self._now(model_registry, invitation.id).uses == 1
        assert self._spent(model_registry, invitation.id)

    def test_a_legacy_acceptance_its_acceptor_deletes_frees_nothing(
        self, server, model_registry
    ):
        """A row written the old way, by the acceptor themselves, marked by
        005's backfill as having taken a use. The invitees delete filter
        already refuses the acceptor; should a delete of theirs get through
        all the same, it gives no use back (defence in depth)."""
        _, invitation = self._invitation(server, model_registry)
        acceptor = create_user(server)
        bll._take_use(str(invitation.id), model_registry, limited=True)
        legacy = InviteeManager(
            requester_id=acceptor.id, model_registry=model_registry
        ).create(
            invitation_id=invitation.id,
            email=acceptor.email,
            accepted_at=datetime.now(timezone.utc),
            user_id=acceptor.id,
        )
        bll._mark_use_taken(legacy.id, model_registry)
        assert str(legacy.created_by_user_id) == str(acceptor.id)

        try:
            InviteeManager(
                requester_id=acceptor.id, model_registry=model_registry
            ).delete(legacy.id)
        except HTTPException as refused:
            assert refused.status_code in (403, 404)
        assert self._now(model_registry, invitation.id).uses == 1

        # Their delete, had it gone through: the row deleted, the use kept.
        _soft_delete(model_registry, InviteeModel, legacy.id)
        bll._return_use_of(str(legacy.id), model_registry, str(acceptor.id))
        assert self._now(model_registry, invitation.id).uses == 1
        assert self._spent(model_registry, invitation.id)

        # Anyone else's delete of it returns the use, once.
        bll._return_use_of(str(legacy.id), model_registry, env("ROOT_ID"))
        bll._return_use_of(str(legacy.id), model_registry, env("ROOT_ID"))
        assert self._now(model_registry, invitation.id).uses == 0

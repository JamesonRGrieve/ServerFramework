# SPDX-License-Identifier: AGPL-3.0-or-later
"""Item 59 - device-pairing BLL tests against a real ModelRegistry & DB."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing import (
    DevicePairingManager,
    DevicePairingRequestModel,
    device_pairing_grant_validator,
)
from zephyrex.extensions.auth_device_pairing.EXT_Auth_DevicePairing import (
    EXT_Auth_DevicePairing,
)
from zephyrex.lib.Environment import env
from zephyrex.extensions.auth_session.BLL_Session import SessionModel
from zephyrex.logic.BLL_Auth import (
    InvalidGrantError,
    PasswordlessGrantRegistry,
    UserIdGrantPayload,
    UserManager,
)


@pytest.fixture(autouse=True)
def _ensure_grant_registered():
    from zephyrex.extensions.auth_device_pairing.BLL_Auth_DevicePairing import (
        device_pairing_grant_validator,
    )

    PasswordlessGrantRegistry.register("device_pairing", device_pairing_grant_validator)
    yield


def _extract_raw_token_from_payload(payload: str) -> str:
    """The QR payload is a deep-link URL with ?token= or #token=, or the raw
    token."""
    for marker in ("?token=", "#token="):
        if marker in payload:
            return payload.split(marker, 1)[1]
    return payload


class TestDevicePairing(ExtensionServerMixin):
    extension_class = EXT_Auth_DevicePairing

    def _manager(self, model_registry):
        return DevicePairingManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        )

    # ------------------------------------------------------------------
    # The QR link (card 253: #token= once the client reads the fragment)
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "fragment, marker", [("false", "/approve?token="), ("true", "/approve#token=")]
    )
    def test_the_qr_link_carries_the_token_where_configured(
        self, model_registry, set_env, fragment, marker
    ):
        base = "https://app.example/user/pair"
        set_env("PAIRING_BASE_URL", base)
        set_env("LINK_TOKEN_IN_FRAGMENT", fragment)

        result = self._manager(model_registry).request_pairing(
            device_type="mobile", device_name="phone"
        )

        assert result.qr_payload.startswith(base + marker)
        assert result.qr_payload.count("token=") == 1

    # ------------------------------------------------------------------
    # Token expiry
    # ------------------------------------------------------------------

    def test_expired_token_cannot_be_approved(self, model_registry, admin_a):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile", device_name="phone")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)

        DB = DevicePairingRequestModel.DB(model_registry.DB.manager.Base)
        DB.update(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=result.pairing_id,
            new_properties={
                "expires_at": datetime.now(timezone.utc) - timedelta(seconds=10),
            },
        )

        with pytest.raises(InvalidGrantError):
            manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)

    # ------------------------------------------------------------------
    # Replay protection
    # ------------------------------------------------------------------

    def test_approve_replay_fails(self, model_registry, admin_a):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)

        first = manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)
        assert first.state == "approved"
        assert first.user_id == admin_a.id

        with pytest.raises(InvalidGrantError):
            manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)

    # ------------------------------------------------------------------
    # An unissued/garbage token is rejected (shared resolver's constant-time
    # bcrypt confirm returns no match)
    # ------------------------------------------------------------------

    def test_approve_wrong_token_rejected(self, model_registry, admin_a):
        manager = self._manager(model_registry)
        # An unissued token has no matching fingerprint row, so the shared
        # resolver finds no candidate and approval is rejected. (No pairing is
        # created, keeping the shared DB state hermetic for sibling tests.)
        with pytest.raises(InvalidGrantError):
            manager.approve_pairing(
                token="not-a-real-token", approver_user_id=admin_a.id
            )

    # ------------------------------------------------------------------
    # grant validator (shared factory) resolves a live user and guards a
    # missing model_registry
    # ------------------------------------------------------------------

    def test_grant_validator_resolves_user_and_guards_missing_registry(
        self, model_registry, admin_a
    ):
        user = device_pairing_grant_validator(
            UserIdGrantPayload(user_id=admin_a.id, model_registry=model_registry)
        )
        assert user.id == admin_a.id

        with pytest.raises(InvalidGrantError) as exc:
            device_pairing_grant_validator(
                UserIdGrantPayload(user_id=admin_a.id, model_registry=None)
            )
        assert "Device-pairing grant payload missing model_registry" in exc.value.detail

    # ------------------------------------------------------------------
    # Denial path
    # ------------------------------------------------------------------

    def test_deny_marks_pairing_denied_and_blocks_subsequent_approve(
        self, model_registry, admin_a
    ):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="desktop")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)

        denied = manager.deny_pairing(token=raw_token, approver_user_id=admin_a.id)
        assert denied.state == "denied"

        status = manager.get_status(result.pairing_id, result.binding)
        assert status.state == "denied"
        assert status.token is None

        with pytest.raises(InvalidGrantError):
            manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)

    # ------------------------------------------------------------------
    # Unauthenticated approve rejected
    # ------------------------------------------------------------------

    def test_unauthenticated_approve_rejected(self, model_registry):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)

        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            manager.approve_pairing(token=raw_token, approver_user_id="")
        assert exc_info.value.status_code == 401

    # ------------------------------------------------------------------
    # Awaiting-approval session unusable until approved
    # ------------------------------------------------------------------

    def test_awaiting_approval_no_session_until_approved(self, model_registry, admin_a):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")

        status = manager.get_status(result.pairing_id, result.binding)
        assert status.state == "pending"
        assert status.token is None

        # No SessionModel row should yet exist for this pairing.
        SessionDB = SessionModel.DB(model_registry.DB.manager.Base)
        sessions = SessionDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[SessionDB.grant_type == "device_pairing"],
            return_type="dto",
            override_dto=SessionModel,
        )
        # We may have other approved pairings from prior tests; ensure none
        # are linked back to this still-pending pairing.
        DB = DevicePairingRequestModel.DB(model_registry.DB.manager.Base)
        rows = DB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[DB.id == result.pairing_id],
            return_type="dto",
            override_dto=DevicePairingRequestModel,
        )
        assert rows[0].pending_session_id is None
        assert rows[0].approver_user_id is None

        # Approve and check that the session now exists.
        raw_token = _extract_raw_token_from_payload(result.qr_payload)
        manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)

        post_status = manager.get_status(result.pairing_id, result.binding)
        assert post_status.state == "approved"
        assert post_status.token is not None
        assert post_status.user_id == admin_a.id

    # ------------------------------------------------------------------
    # Delivery: the binding holder gets the session once; the id alone never
    # ------------------------------------------------------------------

    def test_the_binding_holder_takes_delivery_once(self, model_registry, admin_a):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="web")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)
        manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)

        by_id = manager.get_status(result.pairing_id)
        assert (by_id.state, by_id.token, by_id.user_id) == ("approved", None, None)

        polled = manager.get_status(result.pairing_id, result.binding)
        assert polled.user_id == admin_a.id
        assert polled.token is not None
        SessionDB = SessionModel.DB(model_registry.DB.manager.Base)
        sessions = SessionDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[
                SessionDB.session_key == UserManager._decode_jwt(polled.token)["jti"]
            ],
            return_type="dto",
            override_dto=SessionModel,
        )
        assert [s.grant_type for s in sessions] == ["device_pairing"]
        user = UserManager.auth(
            model_registry=model_registry, authorization=f"Bearer {polled.token}"
        )
        assert user.id == admin_a.id

        again = manager.get_status(result.pairing_id, result.binding)
        assert (again.state, again.token) == ("approved", None)

    # ------------------------------------------------------------------
    # Status: expired pairings report "expired"
    # ------------------------------------------------------------------

    def test_status_reports_expired_for_lapsed_pairing(self, model_registry):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")
        DB = DevicePairingRequestModel.DB(model_registry.DB.manager.Base)
        DB.update(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=result.pairing_id,
            new_properties={
                "expires_at": datetime.now(timezone.utc) - timedelta(seconds=1),
            },
        )
        status = manager.get_status(result.pairing_id)
        assert status.state == "expired"

    # ------------------------------------------------------------------
    # SSE generator: emits a single terminal event then closes
    # ------------------------------------------------------------------

    def test_sse_generator_emits_terminal_event_on_approval(
        self, model_registry, admin_a
    ):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)
        manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)

        async def collect():
            chunks = []
            agen = manager.stream_status(result.pairing_id, poll_interval=0.05)
            async for chunk in agen:
                chunks.append(chunk)
            return chunks

        chunks = asyncio.run(collect())
        assert len(chunks) == 1
        assert chunks[0].startswith("event: approved\n")
        # The stream reports state; the session is delivered by status reads.
        assert '"token":null' in chunks[0]

    def test_sse_reads_do_not_hold_the_event_loop(self, model_registry, admin_a):
        """A stream polls for the pairing's whole TTL; a slow read on one
        stream must not stall every other request on the worker's loop."""
        import time

        slow_seconds = 1.0
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)
        manager.approve_pairing(token=raw_token, approver_user_id=admin_a.id)
        read = manager._get_row_by_id

        def slow_read(pairing_id):
            time.sleep(slow_seconds)  # a database that takes its time
            return read(pairing_id)

        setattr(manager, "_get_row_by_id", slow_read)

        async def concurrently():
            agen = manager.stream_status(result.pairing_id, poll_interval=0.05)
            first = asyncio.ensure_future(agen.__anext__())
            started = time.monotonic()
            await asyncio.sleep(0.05)  # another request's turn on the loop
            waited = time.monotonic() - started
            return waited, await first

        waited, chunk = asyncio.run(concurrently())
        assert waited < slow_seconds / 2, waited
        assert chunk.startswith("event: approved\n")

    def test_sse_generator_emits_denied_event(self, model_registry, admin_a):
        manager = self._manager(model_registry)
        result = manager.request_pairing(device_type="mobile")
        raw_token = _extract_raw_token_from_payload(result.qr_payload)
        manager.deny_pairing(token=raw_token, approver_user_id=admin_a.id)

        async def collect():
            chunks = []
            agen = manager.stream_status(result.pairing_id, poll_interval=0.05)
            async for chunk in agen:
                chunks.append(chunk)
            return chunks

        chunks = asyncio.run(collect())
        assert len(chunks) == 1
        assert chunks[0].startswith("event: denied\n")

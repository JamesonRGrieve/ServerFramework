# SPDX-License-Identifier: AGPL-3.0-or-later
"""Emailed MFA codes (SFO #121): enrolling an email method, and answering a
login's challenge with a code sent to it."""

import base64
import re
import uuid
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_mfa import BLL_Auth_MFA
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
    EMAIL_CODE_SENDS,
    EMAIL_CODE_TRIES,
    MAX_UNPROVEN_EMAIL_METHODS,
    UNPROVEN_ADDRESS_SENDS,
    MultifactorEmailCodeModel,
    MultifactorMethodManager,
    email_codes_available,
    issue_email_code,
    redeem_email_code,
)
from zephyrex.extensions.auth_mfa.EXT_Auth_MFA import EXT_Auth_MFA
from zephyrex.extensions.email.EXT_EMail import EXT_EMail
from zephyrex.extensions.meta_logging.BLL_Meta_Logging import AuditLogManager
from zephyrex.lib.DateTimeUtils import utc_now
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import (
    reset_lockout_state,
    reset_rate_limit_counts,
    within_limit,
)
from zephyrex.lib.SingleUseToken import issue_single_use_token
from zephyrex.logic.BLL_Auth.user import MFA_CHALLENGE_AUDIENCE
from zephyrex.testing.factories import TEST_PASSWORD, create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

MFA = "/v1/user/mfa"
LOGIN_CODE = f"{MFA}/email/challenge"
AUTHORIZE_MFA = "/v1/user/authorize/mfa"

Mail = Tuple[str, str]


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> Iterator[List[Mail]]:
    """(recipient, code) of each email, caught at the email extension's
    door. The test app has no mail provider, so it is said to have one."""
    sent: List[Mail] = []

    def queue_email(recipient: str, subject: str, body: str) -> None:
        found = re.search(r"\b\d{6}\b", body)
        assert found, body
        sent.append((recipient, found.group()))

    monkeypatch.setattr(EXT_EMail, "queue_email", queue_email)
    monkeypatch.setattr(BLL_Auth_MFA, "email_codes_available", lambda registry: True)
    reset_rate_limit_counts()
    reset_lockout_state()
    yield sent
    reset_rate_limit_counts()
    reset_lockout_state()


def _wrong(code: str) -> str:
    return f"{(int(code) + 1) % 10**6:06d}"


class TestEmailCodes(ExtensionServerMixin):
    extension_class = EXT_Auth_MFA
    with_optional_extensions = ("email", "meta_logging")

    def _user(self, server: Any) -> Any:
        user = create_user(
            server,
            email=f"mfa_mail_{uuid.uuid4().hex[:8]}@example.com",
            password=TEST_PASSWORD,
        )
        server.cookies.clear()
        return user

    def _headers(self, user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    def _method(self, server: Any, user: Any, address: str = "") -> str:
        method = MultifactorMethodManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        ).create(method_type="email", identifier=address or user.email)
        return str(method.id)

    def _enrolled(self, server: Any, outbox: List[Mail]) -> Tuple[Any, str]:
        user = self._user(server)
        method_id = self._method(server, user)
        headers = self._headers(user)
        sent = server.post(f"{MFA}/{method_id}/send", headers=headers)
        assert sent.status_code == 200, sent.text
        assert sent.json() == {"status": "accepted"}
        verified = server.post(
            f"{MFA}/{method_id}/verify", json={"code": outbox[-1][1]}, headers=headers
        )
        assert verified.json() == {"verified": True}, verified.text
        return user, method_id

    def _challenge(self, server: Any, user: Any) -> Dict[str, Any]:
        basic = base64.b64encode(f"{user.email}:{TEST_PASSWORD}".encode()).decode()
        response = server.post(
            "/v1/user/authorize", headers={"Authorization": f"Basic {basic}"}
        )
        assert response.status_code == 200, response.text
        body: Dict[str, Any] = response.json()
        return body

    def test_an_emailed_code_completes_the_login_once(self, server, outbox):
        user, method_id = self._enrolled(server, outbox)
        challenge = self._challenge(server, user)
        assert challenge["methods"] == [{"id": method_id, "method_type": "email"}]
        token = challenge["challenge_token"]

        sent = server.post(
            LOGIN_CODE, json={"challenge_token": token, "method_id": method_id}
        )
        assert sent.status_code == 200, sent.text
        recipient, code = outbox[-1]
        assert recipient == user.email
        assert code not in sent.text

        wrong = server.post(
            AUTHORIZE_MFA, json={"challenge_token": token, "code": _wrong(code)}
        )
        assert wrong.status_code == 401, wrong.text
        done = server.post(AUTHORIZE_MFA, json={"challenge_token": token, "code": code})
        assert done.status_code == 200, done.text
        assert done.json()["user"]["id"] == user.id
        server.cookies.clear()

        # The code is spent: a new challenge does not take it again.
        again = server.post(
            AUTHORIZE_MFA,
            json={
                "challenge_token": self._challenge(server, user)["challenge_token"],
                "code": code,
            },
        )
        assert again.status_code == 401, again.text

    def test_an_unproven_address_is_no_second_factor(self, server, outbox):
        user = self._user(server)
        self._method(server, user)
        assert "mfa_required" not in self._challenge(server, user)
        server.cookies.clear()

    def test_a_login_code_needs_a_challenge_for_that_account(self, server, outbox):
        user, method_id = self._enrolled(server, outbox)
        other, _ = self._enrolled(server, outbox)
        others = self._challenge(server, other)["challenge_token"]
        before = len(outbox)
        for token in ("not-a-token", user.jwt, others):
            refused = server.post(
                LOGIN_CODE, json={"challenge_token": token, "method_id": method_id}
            )
            assert refused.status_code == 401, refused.text
        assert len(outbox) == before

    def test_another_user_cannot_send_to_a_method(self, server, outbox):
        _, method_id = self._enrolled(server, outbox)
        before = len(outbox)
        refused = server.post(
            f"{MFA}/{method_id}/send", headers=self._headers(self._user(server))
        )
        assert refused.status_code in (403, 404), refused.text
        assert server.post(f"{MFA}/{method_id}/send").status_code == 401
        assert len(outbox) == before

    def test_only_the_latest_code_of_this_method_works(self, server, outbox):
        registry = server.app.state.model_registry
        user = self._user(server)
        method_id = self._method(server, user)
        other_id = self._method(server, user)
        first, minutes = issue_email_code(registry, method_id)
        second, _ = issue_email_code(registry, method_id)
        assert minutes == 10
        if first != second:
            assert not redeem_email_code(registry, method_id, first)
        assert not redeem_email_code(registry, other_id, second)
        assert redeem_email_code(registry, method_id, f" {second} ")
        assert not redeem_email_code(registry, method_id, second)

    def test_an_expired_code_is_refused(self, server, outbox, monkeypatch):
        registry = server.app.state.model_registry
        method_id = self._method(server, self._user(server))
        code, minutes = issue_email_code(registry, method_id)
        later = utc_now() + timedelta(minutes=minutes, seconds=1)
        monkeypatch.setattr(BLL_Auth_MFA, "utc_now", lambda: later)
        assert not redeem_email_code(registry, method_id, code)

    def test_a_code_takes_a_few_guesses_only(self, server, outbox):
        registry = server.app.state.model_registry
        method_id = self._method(server, self._user(server))
        code, _ = issue_email_code(registry, method_id)
        for _ in range(EMAIL_CODE_TRIES - 1):
            assert not redeem_email_code(registry, method_id, _wrong(code))
        assert redeem_email_code(registry, method_id, code)
        code, _ = issue_email_code(registry, method_id)
        for _ in range(EMAIL_CODE_TRIES):
            assert not redeem_email_code(registry, method_id, _wrong(code))
        assert not redeem_email_code(registry, method_id, code)

    @pytest.mark.parametrize(
        "one, other, same",
        [
            ("Ada@example.com", "ada+x@example.com", True),
            ("a.da@example.com", "ada@example.com", False),
            ("a.d.a+x@gmail.com", "ada@googlemail.com", True),
        ],
    )
    def test_what_counts_as_one_mailbox(self, one, other, same):
        assert (BLL_Auth_MFA._mailbox(one) == BLL_Auth_MFA._mailbox(other)) is same

    def test_setting_a_method_up_takes_a_recent_sign_in(self, server, outbox, set_env):
        """The session alone, however it was come by, is not enough."""
        user = self._user(server)
        headers = self._headers(user)
        email_id = self._method(server, user)
        manager = MultifactorMethodManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )
        app = manager.create(method_type="totp")
        code, _ = issue_email_code(manager.model_registry, email_id)
        steps = (
            ("post", MFA, {"multifactor_method": {"method_type": "totp"}}),
            ("get", f"{MFA}/{app.id}/totp/provisioning", None),
            ("post", f"{MFA}/{email_id}/verify", {"code": code}),
        )

        def answers() -> List[int]:
            return [
                getattr(server, verb)(
                    path, headers=headers, **({"json": sent} if sent else {})
                ).status_code
                for verb, path, sent in steps
            ]

        before = len(manager.list(user_id=user.id))
        set_env("STEP_UP_MAX_AGE_SECONDS", "-1")
        assert answers() == [401, 401, 401]
        assert len(manager.list(user_id=user.id)) == before
        assert manager.get(id=email_id).verification is False
        set_env("STEP_UP_MAX_AGE_SECONDS", "900")
        assert answers() == [201, 200, 200]

    def test_the_code_is_not_stored(self, server, outbox):
        registry = server.app.state.model_registry
        method_id = self._method(server, self._user(server))
        code, _ = issue_email_code(registry, method_id)
        CodeDB = MultifactorEmailCodeModel.DB(registry.DB.manager.Base)
        rows = CodeDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            filters=[CodeDB.multifactor_method_id == method_id],
        )
        assert len(rows) == 1
        assert code not in {str(value) for value in rows[0].values()}

    def test_sending_is_limited_per_user(self, server, outbox):
        user = self._user(server)
        headers = self._headers(user)
        ids = [self._method(server, user) for _ in range(2)]
        for n in range(EMAIL_CODE_SENDS):
            sent = server.post(f"{MFA}/{ids[n % 2]}/send", headers=headers)
            assert sent.status_code == 200, sent.text
        refused = server.post(f"{MFA}/{ids[0]}/send", headers=headers)
        assert refused.status_code == 429, refused.text
        assert len(outbox) == EMAIL_CODE_SENDS

    def test_an_unproven_address_is_limited_whoever_asks(self, server, outbox):
        """Many accounts can't fill one stranger's mailbox."""
        name = f"victim_{uuid.uuid4().hex[:8]}"
        accounts = UNPROVEN_ADDRESS_SENDS // EMAIL_CODE_SENDS + 1
        answers = []
        for n in range(accounts):
            user = self._user(server)
            method_id = self._method(server, user, f"{name}+{n}@example.com")
            # Not over HTTP: the limit per caller's address would answer first.
            methods = MultifactorMethodManager(
                requester_id=user.id, model_registry=server.app.state.model_registry
            )
            for _ in range(EMAIL_CODE_SENDS):
                try:
                    methods.send_mfa_code(method_id)
                    answers.append(200)
                except HTTPException as refused:
                    answers.append(refused.status_code)
        assert answers == [200] * UNPROVEN_ADDRESS_SENDS + [429] * EMAIL_CODE_SENDS
        assert len(outbox) == UNPROVEN_ADDRESS_SENDS

    def test_a_proven_address_is_not_held_up_by_strangers(self, server, outbox):
        owner, method_id = self._enrolled(server, outbox)
        for _ in range(UNPROVEN_ADDRESS_SENDS):
            within_limit(
                f"mfa-email-address:{BLL_Auth_MFA._mailbox(owner.email)}",
                UNPROVEN_ADDRESS_SENDS,
                BLL_Auth_MFA.UNPROVEN_ADDRESS_WINDOW_SECONDS,
                fail_closed=True,
            )
        stranger = self._user(server)
        others = self._method(server, stranger, owner.email)
        refused = server.post(f"{MFA}/{others}/send", headers=self._headers(stranger))
        assert refused.status_code == 429, refused.text
        sent = server.post(f"{MFA}/{method_id}/send", headers=self._headers(owner))
        assert sent.status_code == 200, sent.text

    def test_sending_is_limited_per_address_of_the_caller(self):
        send = MultifactorMethodManager.send_mfa_code_route
        assert getattr(send, "_rate_limit_scope") == "ip"

    def test_few_methods_may_wait_for_their_first_code(self, server, outbox):
        user, _ = self._enrolled(server, outbox)
        for n in range(MAX_UNPROVEN_EMAIL_METHODS):
            self._method(server, user, f"waiting_{n}@example.com")
        with pytest.raises(HTTPException) as refused:
            self._method(server, user, "one_more@example.com")
        assert refused.value.status_code == 409

    def test_proving_and_disabling_are_in_the_audit_log(self, server, outbox):
        user, method_id = self._enrolled(server, outbox)
        headers = self._headers(user)
        server.post(f"{MFA}/{method_id}/send", headers=headers)
        disabled = server.post(
            f"{MFA}/{method_id}/disable", json={"code": outbox[-1][1]}, headers=headers
        )
        assert disabled.status_code == 200, disabled.text
        entries = AuditLogManager(
            requester_id=env("ROOT_ID"), model_registry=server.app.state.model_registry
        ).list(resource_id=method_id, action="update")
        assert {entry.user_id for entry in entries} == {user.id}
        assert sorted(entry.additional_data["fields"] for entry in entries) == [
            ["is_enabled", "is_primary"],
            ["verification"],
        ]

    def test_a_method_s_address_cannot_be_moved(self, server, outbox):
        user, method_id = self._enrolled(server, outbox)
        manager = MultifactorMethodManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )
        with pytest.raises(Exception) as refused:
            manager.update(method_id, identifier="elsewhere@example.com")
        assert getattr(refused.value, "status_code", None) == 422
        assert manager.get(id=method_id).identifier == user.email
        # The address itself, sent back unchanged, is no change.
        manager.update(method_id, identifier=user.email, always_ask=True)

    def test_the_address_must_be_an_email(self, server, outbox):
        user = self._user(server)
        manager = MultifactorMethodManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )
        with pytest.raises(Exception) as refused:
            manager.create(method_type="email", identifier="not an address")
        assert getattr(refused.value, "status_code", None) == 422

    def test_disabling_takes_a_fresh_code(self, server, outbox):
        user, method_id = self._enrolled(server, outbox)
        headers = self._headers(user)
        base = f"{MFA}/{method_id}"
        assert server.post(f"{base}/disable", headers=headers).status_code == 403
        assert server.post(f"{base}/send", headers=headers).status_code == 200
        disabled = server.post(
            f"{base}/disable", json={"code": outbox[-1][1]}, headers=headers
        )
        assert disabled.json() == {"disabled": True}, disabled.text
        assert server.post(f"{base}/send", headers=headers).status_code == 409

    def test_query_probes_flat_with_unrelated_data(self, server, outbox):
        """Sending reads the user's own methods and the method's own codes,
        however many others there are."""
        user, method_id = self._enrolled(server, outbox)
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.key in QUERY_PROBES
        ]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        context = ProbeContext(
            server=server,
            user=user,
            team=None,
            entity=None,
            headers=self._headers(user),
        )
        context.extra["method"] = method_id
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "auth_mfa"),
        )


# Query probes (zephyrex.testing.QueryProbes): one proven method, its sends
# counted afresh each call.
def _probe_send(context: ProbeContext) -> Any:
    reset_rate_limit_counts()
    return context.server.post(
        f"{MFA}/{context.extra['method']}/send", headers=context.headers
    )


def _probe_login_send(context: ProbeContext) -> Any:
    reset_rate_limit_counts()
    context.server.cookies.clear()
    token = issue_single_use_token(
        audience=MFA_CHALLENGE_AUDIENCE, subject=context.user.id, ttl_seconds=60
    )
    return context.server.post(
        LOGIN_CODE,
        json={"challenge_token": token, "method_id": context.extra["method"]},
    )


QUERY_PROBES = {
    "MultifactorMethodManager.send_mfa_code_route": _probe_send,
    "MultifactorEmailCodeManager.send_login_code_route": _probe_login_send,
}


def test_codes_need_the_email_extension():
    without = SimpleNamespace(loaded_extension_names=lambda: frozenset({"auth_mfa"}))
    assert not email_codes_available(without)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""#94: a verify link proves a signed-in user's current email. Sending is
rate-limited per user and per address; the token is single-use, expires,
and is stored hashed; redeeming it (POST, or GET from the emailed link)
records the proof only while the account still has the address it was sent
to."""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_email_verification.BLL_Auth_EmailVerification import (
    EmailVerificationTokenModel,
    clear_send_listeners,
    register_send_listener,
)
from zephyrex.extensions.auth_email_verification.EXT_Auth_EmailVerification import (
    EXT_Auth_EmailVerification,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.testing.factories import create_user, current_if_match
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

PREFIX = "/v1/auth/email-verification"
SEND = f"{PREFIX}/send"
REDEEM = f"{PREFIX}/redeem"


def _bearer(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def fresh_rate_limits() -> Iterator[None]:
    """Every request here comes from the test client's one address."""
    from zephyrex.lib.InboundSecurity import reset_rate_limit_counts

    reset_rate_limit_counts()
    yield
    reset_rate_limit_counts()


@pytest.fixture
def inbox() -> Iterator[List[Dict[str, str]]]:
    sent: List[Dict[str, str]] = []

    def listener(email: str, verify_url: str, raw_token: str) -> None:
        sent.append({"email": email, "verify_url": verify_url, "token": raw_token})

    clear_send_listeners()
    register_send_listener(listener)
    yield sent
    clear_send_listeners()


def _user(server: Any) -> Any:
    return create_user(server, email=f"verify_{uuid.uuid4().hex[:8]}@example.com")


def _verified(server: Any, token: str) -> bool:
    me = server.get("/v1/user", headers=_bearer(token))
    assert me.status_code == 200, me.text
    verified: bool = me.json()["user"]["email_verified"]
    return verified


def _change_email(server: Any, token: str, email: str) -> None:
    headers = {**_bearer(token), **current_if_match(server, "/v1/user", _bearer(token))}
    changed = server.put("/v1/user", json={"user": {"email": email}}, headers=headers)
    assert changed.status_code == 200, changed.text


class TestEmailVerification(ExtensionServerMixin):
    extension_class = EXT_Auth_EmailVerification

    def test_the_link_proves_the_current_address(self, server, inbox) -> None:
        user = _user(server)

        sent = server.post(SEND, headers=_bearer(user.jwt))

        assert sent.status_code == 200, sent.text
        assert [m["email"] for m in inbox] == [user.email]
        assert not _verified(server, user.jwt)
        redeemed = server.post(REDEEM, json={"token": inbox[0]["token"]})
        assert redeemed.status_code == 200, redeemed.text
        assert redeemed.json()["verified"] is True
        assert _verified(server, user.jwt)

    def test_the_emailed_link_redeems_by_get(self, server, inbox) -> None:
        user = _user(server)
        server.post(SEND, headers=_bearer(user.jwt))
        assert f"token={inbox[0]['token']}" in inbox[0]["verify_url"]

        redeemed = server.get(REDEEM, params={"token": inbox[0]["token"]})

        assert redeemed.status_code == 200, redeemed.text
        assert _verified(server, user.jwt)

    def test_a_redeem_by_link_logs_no_token(self, server, inbox, caplog) -> None:
        """Nothing the framework or stdlib logging writes while a link is
        redeemed carries its token (uvicorn's access log, which the test
        client does not run, is Logging_url_secrets_test's)."""
        import io
        import logging

        from zephyrex.lib.Logging import route_logs_to

        user = _user(server)
        server.post(SEND, headers=_bearer(user.jwt))
        token = inbox[0]["token"]
        captured = io.StringIO()
        previous = route_logs_to(captured)
        try:
            with caplog.at_level(logging.DEBUG):
                redeemed = server.get(REDEEM, params={"token": token})
                replayed = server.get(REDEEM, params={"token": token})
        finally:
            route_logs_to(previous)
        assert redeemed.status_code == 200, redeemed.text
        assert replayed.status_code == 401, replayed.text
        assert token not in replayed.text
        assert token not in captured.getvalue()
        # The test client's own request log (httpx/httpx2, in this process)
        # writes the URL it was asked to send; it is the caller, not the
        # server, so it is no evidence either way.
        server_side = [
            record.getMessage()
            for record in caplog.records
            if record.name.split(".")[0] not in ("httpx", "httpx2")
        ]
        assert all(token not in line for line in server_side)

    def test_a_token_works_once(self, server, inbox) -> None:
        user = _user(server)
        server.post(SEND, headers=_bearer(user.jwt))
        token = inbox[0]["token"]
        assert server.post(REDEEM, json={"token": token}).status_code == 200

        replayed = server.post(REDEEM, json={"token": token})

        assert replayed.status_code == 401, replayed.text

    def test_an_expired_token_proves_nothing(
        self, server, model_registry, inbox
    ) -> None:
        user = _user(server)
        server.post(SEND, headers=_bearer(user.jwt))
        TokenDB = EmailVerificationTokenModel.DB(model_registry.DB.manager.Base)
        with model_registry.DB.manager._get_db_session() as session:
            session.query(TokenDB).filter(TokenDB.user_id == user.id).update(
                {TokenDB.expires_at: datetime.now(timezone.utc) - timedelta(minutes=1)},
                synchronize_session=False,
            )

        refused = server.post(REDEEM, json={"token": inbox[0]["token"]})

        assert refused.status_code == 401, refused.text
        assert not _verified(server, user.jwt)

    def test_the_token_is_stored_hashed(self, server, model_registry, inbox) -> None:
        user = _user(server)
        server.post(SEND, headers=_bearer(user.jwt))
        raw = inbox[0]["token"]
        TokenDB = EmailVerificationTokenModel.DB(model_registry.DB.manager.Base)
        with model_registry.DB.manager._get_db_session() as session:
            [row] = session.query(TokenDB).filter(TokenDB.user_id == user.id).all()
            stored = [str(getattr(row, c.name)) for c in TokenDB.__table__.columns]
        assert all(raw not in value for value in stored)

    def test_a_link_to_an_address_since_changed_proves_nothing(
        self, server, inbox
    ) -> None:
        user = _user(server)
        server.post(SEND, headers=_bearer(user.jwt))
        _change_email(server, user.jwt, f"moved_{uuid.uuid4().hex[:8]}@example.com")

        stale = server.post(REDEEM, json={"token": inbox[0]["token"]})

        assert stale.status_code == 409, stale.text
        assert not _verified(server, user.jwt)

    def test_sending_needs_a_signed_in_user(self, server, inbox) -> None:
        assert server.post(SEND).status_code == 401
        assert inbox == []

    def test_a_client_page_link_takes_the_fragment_when_on(
        self, server, inbox, set_env
    ) -> None:
        """Card 253: ``#token=`` for a client page once the flag is on."""
        page = "https://app.example/user/verify-email"
        set_env("EMAIL_VERIFICATION_BASE_URL", page)
        set_env("LINK_TOKEN_IN_FRAGMENT", "true")
        user = _user(server)

        server.post(SEND, headers=_bearer(user.jwt))

        assert inbox[0]["verify_url"] == f"{page}#token={inbox[0]['token']}"

    def test_the_server_redeem_link_keeps_the_query_when_on(
        self, server, inbox, set_env
    ) -> None:
        """The server never sees a fragment, so its own GET redeem link keeps
        ``?token=`` whatever the flag says."""
        set_env("LINK_TOKEN_IN_FRAGMENT", "true")
        user = _user(server)

        server.post(SEND, headers=_bearer(user.jwt))

        url = inbox[0]["verify_url"]
        assert url.endswith(f"/redeem?token={inbox[0]['token']}")
        redeemed = server.get(REDEEM, params={"token": inbox[0]["token"]})
        assert redeemed.status_code == 200, redeemed.text

    def test_sending_is_limited_per_user(self, server, inbox, set_env) -> None:
        set_env("EMAIL_VERIFICATION_MAX_PER_HOUR", "2")
        user = _user(server)
        statuses = [
            server.post(SEND, headers=_bearer(user.jwt)).status_code for _ in range(3)
        ]
        assert statuses == [200, 200, 429], statuses
        assert len(inbox) == 2

    def test_sending_is_limited_per_address(self, server, inbox, set_env) -> None:
        """An address another account gave up keeps its count."""
        set_env("EMAIL_VERIFICATION_MAX_PER_HOUR", "2")
        first = _user(server)
        address = first.email
        for _ in range(2):
            assert server.post(SEND, headers=_bearer(first.jwt)).status_code == 200
        _change_email(server, first.jwt, f"gone_{uuid.uuid4().hex[:8]}@example.com")
        second = _user(server)
        _change_email(server, second.jwt, address)

        refused = server.post(SEND, headers=_bearer(second.jwt))

        assert refused.status_code == 429, refused.text
        assert [m["email"] for m in inbox] == [address, address]

    def test_a_user_without_an_email_has_nothing_to_verify(
        self, server, model_registry, inbox
    ) -> None:
        from zephyrex.logic.BLL_Auth import UserModel

        user = _user(server)
        UserModel.DB(model_registry.DB.manager.Base).update(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            id=user.id,
            new_properties={"email": None},
        )
        refused = server.post(SEND, headers=_bearer(user.jwt))
        assert refused.status_code == 400, refused.text
        assert inbox == []


# Query probes (zephyrex.testing.QueryProbes): a new user per call (a
# verified address sends nothing more), from a cleared rate-limit count.
def _probe_send(context: ProbeContext) -> Any:
    reset_rate_limit_counts()
    return context.server.post(SEND, headers=_bearer(_user(context.server).jwt))


def _probe_token(context: ProbeContext) -> str:
    sent = _probe_send(context)
    assert sent.status_code == 200, sent.text
    reset_rate_limit_counts()
    inbox: List[Dict[str, str]] = context.extra["inbox"]
    return inbox[-1]["token"]


def _probe_redeem(context: ProbeContext) -> Any:
    return context.server.post(REDEEM, json={"token": _probe_token(context)})


def _probe_redeem_link(context: ProbeContext) -> Any:
    return context.server.get(REDEEM, params={"token": _probe_token(context)})


QUERY_PROBES = {
    "EmailVerificationManager.send_route": _probe_send,
    "EmailVerificationManager.redeem_route": _probe_redeem,
    "EmailVerificationManager.redeem_link_route": _probe_redeem_link,
}


class TestEmailVerificationQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Auth_EmailVerification

    def test_query_probes_flat_with_unrelated_data(self, server, inbox) -> None:
        """Sending and redeeming read the user's recent links and the one
        redeemed, however many other links there are."""
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "EmailVerificationManager"
        ]
        assert {route.key for route in routes} >= set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=None,
                team=None,
                entity=None,
                headers={},
                extra={"inbox": inbox},
            ),
            registry.database_manager.engine,
            extension_tables(
                registry.database_manager.Base.metadata, "auth_email_verification"
            ),
        )

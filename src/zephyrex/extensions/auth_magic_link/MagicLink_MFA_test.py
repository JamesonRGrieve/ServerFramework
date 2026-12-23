# SPDX-License-Identifier: AGPL-3.0-or-later
"""A magic link proves the email only: for a user with a verified second
factor it yields the MFA challenge, not a session, exactly as a password
login does."""

import os
import time
import uuid
from typing import Any, Iterator, List

import pytest
from fastapi.testclient import TestClient

from conftest import CORE_COMPANION_EXTENSIONS
from zephyrex.extensions.auth_magic_link.BLL_Auth_MagicLink import (
    clear_send_listeners,
    register_send_listener,
)
from zephyrex.extensions.auth_mfa.BLL_Auth_MFA import (
    MultifactorMethodManager,
    MultifactorMethodType,
)
from zephyrex.lib.SessionCookies import SESSION_COOKIE
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

pyotp = pytest.importorskip("pyotp")


@pytest.fixture(scope="module")
def server(request) -> TestClient:
    from zephyrex.testing.apps import build_for
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    prepare_test_registry()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    app = build_for(
        request,
        db_prefix=f"test.magiclink_mfa.{worker}",
        extensions=",".join(
            ["auth_magic_link", "auth_mfa", *CORE_COMPANION_EXTENSIONS]
        ),
    )
    # Secure session cookies only travel over https.
    return TestClient(app, base_url="https://testserver")


@pytest.fixture
def inbox() -> Iterator[List[str]]:
    tokens: List[str] = []
    clear_send_listeners()
    register_send_listener(
        lambda email, magic_link_url, raw_token: tokens.append(raw_token)
    )
    yield tokens
    clear_send_listeners()


def _link_login(server: Any, email: str, inbox: List[str]) -> Any:
    requested = server.post("/v1/auth/magic-link/request", json={"email": email})
    assert requested.status_code in (200, 202), requested.text
    return server.post(
        "/v1/auth/magic-link/verify", json={"token": inbox[-1], "email": email}
    )


def test_an_mfa_user_gets_the_challenge_and_no_session(server, inbox):
    user = create_user(server, email=f"link_mfa_{uuid.uuid4().hex[:8]}@example.com")
    manager = MultifactorMethodManager(
        requester_id=user.id, model_registry=server.app.state.model_registry
    )
    method = manager.create(method_type=MultifactorMethodType.TOTP)
    totp = pyotp.TOTP(manager.totp_provisioning_route(method.id)["secret"])
    assert manager.verify_mfa_code(method.id, totp.now())
    server.cookies.clear()

    verified = _link_login(server, user.email, inbox)
    assert verified.status_code == 200, verified.text
    body = verified.json()
    assert body["mfa_required"] is True
    assert body["token"] is None and body["session_key"] is None
    assert SESSION_COOKIE not in server.cookies

    completed = server.post(
        "/v1/user/authorize/mfa",
        json={
            "challenge_token": body["challenge_token"],
            "code": totp.at(time.time() + totp.interval),
        },
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["user"]["id"] == user.id
    assert server.cookies[SESSION_COOKIE] == completed.json()["token"]


def test_a_link_request_answers_whatever_the_mail_provider_does(server, inbox):
    """Email comes with this extension (a required dependency, so an sso app
    that declines magic-link leaves email out with it); with no mail
    provider configured the request still answers normally: mail goes out
    in the background and never fails the request."""
    user = create_user(server, email=f"nomail_{uuid.uuid4().hex[:8]}@example.com")
    # Signed out, as a browser asking for a link is.
    server.cookies.clear()
    requested = server.post("/v1/auth/magic-link/request", json={"email": user.email})
    assert requested.status_code in (200, 202), requested.text
    assert "email" in server.app.state.model_registry.loaded_extension_names()


def test_a_user_without_mfa_is_signed_in_by_the_link(server, inbox):
    user = create_user(server, email=f"link_{uuid.uuid4().hex[:8]}@example.com")
    server.cookies.clear()

    verified = _link_login(server, user.email, inbox)
    assert verified.status_code == 200, verified.text
    body = verified.json()
    assert body["mfa_required"] is False and body["token"]
    assert server.cookies[SESSION_COOKIE] == body["token"]


# Query probes (zephyrex.testing.QueryProbes): a new user per call, each
# request from a cleared rate-limit count.
def _probe_email(context: ProbeContext) -> str:
    reset_rate_limit_counts()
    email = f"link_probe_{uuid.uuid4().hex[:8]}@example.com"
    create_user(context.server, email=email)
    # A browser with no session: signing the user up left its session
    # cookie, and a post carrying one needs a CSRF token.
    context.server.cookies.clear()
    return email


def _probe_request(context: ProbeContext) -> Any:
    return context.server.post(
        "/v1/auth/magic-link/request", json={"email": _probe_email(context)}
    )


def _probe_verify(context: ProbeContext) -> Any:
    email = _probe_email(context)
    requested = context.server.post(
        "/v1/auth/magic-link/request", json={"email": email}
    )
    assert requested.status_code in (200, 202), requested.text
    reset_rate_limit_counts()
    context.server.cookies.clear()
    inbox: List[str] = context.extra["inbox"]
    return context.server.post(
        "/v1/auth/magic-link/verify", json={"token": inbox[-1], "email": email}
    )


QUERY_PROBES = {
    "MagicLinkManager.request_route": _probe_request,
    "MagicLinkManager.verify_route": _probe_verify,
}


def test_query_probes_flat_with_unrelated_data(server, inbox):
    """Requesting and redeeming a link read the account and the link, however
    many other links there are."""
    routes = [
        route
        for route in iter_custom_routes(server.app)
        if route.manager.__name__ == "MagicLinkManager"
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
        extension_tables(registry.database_manager.Base.metadata, "auth_magic_link"),
    )

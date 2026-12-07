# SPDX-License-Identifier: AGPL-3.0-or-later
"""The order of the middleware stack, end to end.

- Every refusal a middleware makes itself (413, 429) carries the security
  headers and the CORS headers: those two layers are outermost.
- A browser session (cookie) sets the request's user as a bearer token does,
  so a per-user rate limit holds for it.
- A non-JSON body is transcoded only after the rate limiter has counted it.
- Under a root path, and with a format suffix, a request still counts against
  its route's rate limit, and the cross-site write allowlist still matches.
"""

import base64
import uuid
from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from zephyrex.lib.InboundSecurity import (
    _RATE_LIMIT_REGISTRY,
    DEFAULT_AUTH_RATE_LIMIT,
    parse_rate_spec,
    register_rate_limited_route,
)
from zephyrex.lib.SessionCookies import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    SessionCookieMiddleware,
    accept_cross_site_writes,
)
from zephyrex.testing.factories import TEST_PASSWORD, create_user

# The app's own origin passes the cross-site write check; CORS still answers
# it. Another site's origin is refused before any limit counts it.
ORIGIN = "http://testserver"
ELSEWHERE = "https://elsewhere.example"
AUTH_LIMIT, _ = parse_rate_spec(DEFAULT_AUTH_RATE_LIMIT)
INVALID_REGISTRATION: Dict[str, Any] = {"user": {}}


def _assert_outer_headers(response: Any) -> None:
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("access-control-allow-origin")


def _exhaust_registration(client: TestClient, path: str = "/v1/user", **kw) -> None:
    for _ in range(AUTH_LIMIT):
        assert client.post(path, **kw).status_code != 429


@pytest.fixture
def user_scoped_limit_on_me() -> Iterator[int]:
    """GET /v1/user limited to 2 a minute per user, for this test only."""
    register_rate_limited_route(
        "GET", "/v1/user", count=2, window_seconds=60, scope="user"
    )
    try:
        yield 2
    finally:
        _RATE_LIMIT_REGISTRY.pop(("GET", "/v1/user"), None)


# --- refusals carry the outer headers ------------------------------------


def test_a_body_size_refusal_carries_security_and_cors_headers(server):
    too_big = b"{" + b" " * (10 * 1024 * 1024 + 1) + b"}"
    response = server.post(
        "/v1/user",
        content=too_big,
        headers={"Content-Type": "application/json", "Origin": ORIGIN},
    )
    assert response.status_code == 413
    _assert_outer_headers(response)


def test_a_rate_limit_refusal_carries_security_and_cors_headers(server):
    headers = {"Origin": ORIGIN}
    _exhaust_registration(server, json=INVALID_REGISTRATION, headers=headers)
    over = server.post("/v1/user", json=INVALID_REGISTRATION, headers=headers)
    assert over.status_code == 429
    _assert_outer_headers(over)


# --- a cookie session is a user to the rate limiter ----------------------


def _signed_in_browser(server: Any) -> TestClient:
    user = create_user(server, email=f"mw_{uuid.uuid4().hex[:8]}@example.com")
    browser = TestClient(server.app, base_url="https://testserver")
    credentials = base64.b64encode(f"{user.email}:{TEST_PASSWORD}".encode()).decode()
    login = browser.post(
        "/v1/user/authorize", headers={"Authorization": f"Basic {credentials}"}
    )
    assert login.status_code == 200, login.text
    assert browser.cookies[SESSION_COOKIE] and browser.cookies[CSRF_COOKIE]
    return browser


def test_a_per_user_limit_holds_for_a_cookie_session(server, user_scoped_limit_on_me):
    browser = _signed_in_browser(server)
    statuses = [
        browser.get("/v1/user").status_code for _ in range(user_scoped_limit_on_me + 1)
    ]
    assert statuses[:-1] == [200] * user_scoped_limit_on_me
    assert statuses[-1] == 429


def test_a_per_user_limit_holds_for_a_bearer_token(server, user_scoped_limit_on_me):
    user = create_user(server, email=f"mw_{uuid.uuid4().hex[:8]}@example.com")
    bearer = {"Authorization": f"Bearer {user.jwt}"}
    statuses = [
        server.get("/v1/user", headers=bearer).status_code
        for _ in range(user_scoped_limit_on_me + 1)
    ]
    assert statuses[-1] == 429


def test_a_per_user_limit_counts_each_cookie_user_apart(
    server, user_scoped_limit_on_me
):
    first, second = _signed_in_browser(server), _signed_in_browser(server)
    for _ in range(user_scoped_limit_on_me):
        assert first.get("/v1/user").status_code == 200
    assert second.get("/v1/user").status_code == 200


# --- what the rate limiter counts ----------------------------------------


def test_a_non_json_body_is_counted_before_it_is_parsed(server):
    """Malformed YAML is refused (422) by transcoding, which now runs inside
    the limiter: the attempts still count, and the next one is 429."""
    yaml_headers = {"Content-Type": "application/yaml"}
    statuses = [
        server.post("/v1/user", content=b"user: [", headers=yaml_headers).status_code
        for _ in range(AUTH_LIMIT)
    ]
    assert set(statuses) == {422}
    over = server.post("/v1/user", content=b"user: [", headers=yaml_headers)
    assert over.status_code == 429


def test_a_format_suffix_counts_against_its_route(server):
    _exhaust_registration(server, "/v1/user.json", json=INVALID_REGISTRATION)
    assert server.post("/v1/user", json=INVALID_REGISTRATION).status_code == 429
    assert server.post("/v1/user.yaml", json=INVALID_REGISTRATION).status_code == 429


def test_a_root_path_request_counts_against_its_route(server):
    """Behind a proxy that forwards /api/..., the ASGI path carries /api."""
    proxied = TestClient(server.app, root_path="/api")
    _exhaust_registration(proxied, "/api/v1/user", json=INVALID_REGISTRATION)
    over = proxied.post("/api/v1/user", json=INVALID_REGISTRATION)
    assert over.status_code == 429


# --- the cross-site write allowlist under a root path --------------------

PROBE = "/v1/mw-stack-probe/cross-site"
accept_cross_site_writes(PROBE)


async def _accept(scope, receive, send):
    await JSONResponse({"reached": True})(scope, receive, send)


@pytest.mark.parametrize("root_path", ["", "/api"])
def test_an_allowed_cross_site_write_passes_under_a_root_path(root_path):
    client = TestClient(SessionCookieMiddleware(_accept), root_path=root_path)
    response = client.post(f"{root_path}{PROBE}", headers={"Origin": ELSEWHERE})
    assert response.status_code == 200
    assert response.json() == {"reached": True}


@pytest.mark.parametrize("root_path", ["", "/api"])
def test_other_cross_site_writes_are_still_refused(root_path):
    client = TestClient(SessionCookieMiddleware(_accept), root_path=root_path)
    response = client.post(f"{root_path}/v1/user", headers={"Origin": ELSEWHERE})
    assert response.status_code == 403

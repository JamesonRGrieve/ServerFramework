# SPDX-License-Identifier: AGPL-3.0-or-later
"""SessionCookieMiddleware against a bare app that echoes the Authorization
header it receives, and the cookie helpers' attributes."""

import pytest
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.testclient import TestClient

from zephyrex.lib.Environment import refresh_settings

from zephyrex.lib.SessionCookies import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    SessionCookieMiddleware,
    accept_cross_site_writes,
    clear_session_cookies,
    set_session_cookies,
)

MAX_AGE = 3600


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(SessionCookieMiddleware)

    @app.api_route("/echo", methods=["GET", "POST", "DELETE"])
    def echo(request: Request):
        return {"authorization": request.headers.get("authorization")}

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_json(
            {"authorization": websocket.headers.get("authorization")}
        )
        await websocket.close()

    @app.get("/stale")
    def stale():
        raise HTTPException(status_code=401, detail="Session revoked")

    @app.get("/fresher")
    def fresher():
        from zephyrex.logic.BLL_Auth.recent_auth import step_up_refusal

        raise step_up_refusal("do this", 900)

    @app.post("/login")
    def login(response: Response):
        set_session_cookies(response, "session-jwt", MAX_AGE)
        return {}

    @app.post("/logout")
    def logout(response: Response):
        clear_session_cookies(response)
        return {}

    return app


@pytest.fixture
def client():
    # Secure cookies are only sent back over https.
    return TestClient(_app(), base_url="https://testserver")


def _logged_in(client) -> str:
    assert client.post("/login").status_code == 200
    csrf: str = client.cookies[CSRF_COOKIE]
    return csrf


def test_login_sets_both_cookies_with_the_agreed_attributes(client):
    response = client.post("/login")
    set_cookies = response.headers.get_list("set-cookie")
    session = next(c for c in set_cookies if c.startswith(f"{SESSION_COOKIE}="))
    csrf = next(c for c in set_cookies if c.startswith(f"{CSRF_COOKIE}="))
    for cookie in (session, csrf):
        lowered = cookie.lower()
        for attribute in ("secure", "samesite=lax", "path=/", f"max-age={MAX_AGE}"):
            assert attribute in lowered, cookie
    assert "httponly" in session.lower()
    assert "httponly" not in csrf.lower()


def test_cookie_authenticates_safe_requests(client):
    _logged_in(client)
    assert client.get("/echo").json() == {"authorization": "Bearer session-jwt"}


def test_no_cookie_no_header(client):
    assert client.get("/echo").json() == {"authorization": None}


@pytest.mark.parametrize("header", ["Authorization", "X-API-Key"])
def test_explicit_credentials_win_over_the_cookie(client, header):
    _logged_in(client)
    response = client.post("/echo", headers={header: "Bearer explicit"})
    assert response.status_code == 200
    expected = "Bearer explicit" if header == "Authorization" else None
    assert response.json() == {"authorization": expected}


@pytest.mark.parametrize("method", ["post", "delete"])
def test_cookie_mutations_need_the_csrf_token(client, method):
    csrf = _logged_in(client)
    send = getattr(client, method)

    assert send("/echo").status_code == 403
    assert send("/echo", headers={"X-CSRF-Token": "forged"}).status_code == 403
    allowed = send("/echo", headers={"X-CSRF-Token": csrf})
    assert allowed.status_code == 200
    assert allowed.json() == {"authorization": "Bearer session-jwt"}


def test_a_401_on_the_cookie_clears_both_cookies(client):
    _logged_in(client)
    assert client.get("/echo").status_code == 200
    assert SESSION_COOKIE in client.cookies

    response = client.get("/stale")
    assert response.status_code == 401
    assert SESSION_COOKIE not in client.cookies
    assert CSRF_COOKIE not in client.cookies


def test_a_step_up_401_on_the_cookie_keeps_both_cookies(client):
    """step_up_required (WWW-Authenticate error="insufficient_user_
    authentication") refuses one action; the session is still good."""
    _logged_in(client)
    response = client.get("/fresher")
    assert response.status_code == 401
    assert "insufficient_user_authentication" in response.headers["www-authenticate"]
    assert response.headers.get_list("set-cookie") == []
    assert client.cookies[SESSION_COOKIE] == "session-jwt"
    assert CSRF_COOKIE in client.cookies


def test_a_401_to_an_explicit_credential_leaves_the_cookies(client):
    """Only a request the cookie authenticated says the cookie is stale."""
    _logged_in(client)
    response = client.get("/stale", headers={"Authorization": "Bearer other"})
    assert response.status_code == 401
    assert SESSION_COOKIE in client.cookies


def _socket_authorization(client, origin=None):
    headers = {"cookie": f"{SESSION_COOKIE}=session-jwt"}
    if origin is not None:
        headers["origin"] = origin
    with client.websocket_connect("/ws", headers=headers) as socket:
        return socket.receive_json()["authorization"]


def test_a_same_origin_socket_is_authenticated_by_the_cookie(client):
    assert _socket_authorization(client, "https://testserver") == "Bearer session-jwt"


@pytest.mark.parametrize(
    "origin", ["https://evil.example", None], ids=["cross-site", "no-origin"]
)
def test_a_cross_site_socket_is_not_authenticated_by_the_cookie(client, origin):
    """Cross-site WebSocket hijacking: another site's page opens a socket and
    the browser attaches the session cookie; the Origin check refuses it."""
    assert _socket_authorization(client, origin) is None


@pytest.mark.parametrize(
    "allowlist, authenticated",
    [("https://app.example", True), ("*", False)],
    ids=["exact-origin", "wildcard"],
)
def test_an_allowlisted_origin_is_authenticated(
    client, monkeypatch, allowlist, authenticated
):
    monkeypatch.setenv("APP_CORS_ALLOWED_ORIGINS", allowlist)
    refresh_settings()
    try:
        authorization = _socket_authorization(client, "https://app.example")
    finally:
        monkeypatch.delenv("APP_CORS_ALLOWED_ORIGINS")
        refresh_settings()
    assert (authorization == "Bearer session-jwt") is authenticated


@pytest.mark.parametrize(
    "origin", ["https://evil.example", "null"], ids=["other-site", "opaque"]
)
def test_a_cross_site_write_without_credentials_is_refused(client, origin):
    """Before a session there is no cookie to double-submit: another site's
    form could register, log in or request a magic link as the visitor."""
    response = client.post("/echo", headers={"Origin": origin})
    assert response.status_code == 403
    assert response.json() == {"detail": "Cross-site request refused"}


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://testserver"},
        {},
        {"Origin": "https://evil.example", "Authorization": "Bearer explicit"},
        {"Origin": "https://evil.example", "X-API-Key": "key"},
    ],
    ids=["same-origin", "no-origin", "bearer", "api-key"],
)
def test_writes_that_cannot_be_forged_pass(client, headers):
    """Same-origin pages and non-browser clients pass; an explicit credential
    header forces a CORS preflight, so a cross-site page cannot send it."""
    assert client.post("/echo", headers=headers).status_code == 200


def test_reads_are_never_refused_for_their_origin(client):
    assert (
        client.get("/echo", headers={"Origin": "https://evil.example"}).status_code
        == 200
    )


def test_an_allowlisted_origin_may_write(client, monkeypatch):
    monkeypatch.setenv("APP_CORS_ALLOWED_ORIGINS", "https://app.example")
    refresh_settings()
    try:
        response = client.post("/echo", headers={"Origin": "https://app.example"})
    finally:
        monkeypatch.delenv("APP_CORS_ALLOWED_ORIGINS")
        refresh_settings()
    assert response.status_code == 200


@pytest.fixture
def cross_site_echo():
    """``/echo`` declared as a path other sites may write to."""
    from zephyrex.lib import SessionCookies

    accept_cross_site_writes("/echo")
    try:
        yield
    finally:
        SessionCookies._CROSS_SITE_WRITE_PATHS.pop()


def test_a_declared_path_takes_cross_site_writes_without_the_session(
    client, cross_site_echo
):
    """An IdP's form post (Origin: the IdP) reaches the route, but never as
    the signed-in user: the session cookie is not turned into a bearer."""
    _logged_in(client)
    response = client.post("/echo", headers={"Origin": "https://idp.example"})
    assert response.status_code == 200
    assert response.json() == {"authorization": None}


def test_a_declared_path_matches_whole_paths_only(client, cross_site_echo):
    response = client.post("/echo/more", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_logout_clears_both_cookies(client):
    _logged_in(client)
    csrf = client.cookies[CSRF_COOKIE]
    client.post("/logout", headers={"X-CSRF-Token": csrf})
    assert SESSION_COOKIE not in client.cookies
    assert CSRF_COOKIE not in client.cookies
    assert client.get("/echo").json() == {"authorization": None}


def test_cookie_domain_comes_from_the_environment(monkeypatch, client):
    monkeypatch.setenv("SESSION_COOKIE_DOMAIN", "example.test")
    refresh_settings()
    try:
        set_cookies = client.post("/login").headers.get_list("set-cookie")
    finally:
        monkeypatch.delenv("SESSION_COOKIE_DOMAIN")
        refresh_settings()
    assert all("domain=example.test" in c.lower() for c in set_cookies)

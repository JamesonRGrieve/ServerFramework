# SPDX-License-Identifier: AGPL-3.0-or-later
"""RequestContextMiddleware: the request's auth memo, its user, deadline,
trace and correlation id, as pure ASGI.

It replaced a BaseHTTPMiddleware that checked the token's session for
revocation (a sync database or Valkey read) on the event loop, outside any
request auth memo, so the route's auth dependency checked it again."""

import asyncio
import threading
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from zephyrex.lib import RequestContext as rc
from zephyrex.lib.RequestContextMiddleware import (
    RequestContextMiddleware,
    correlation_id_for,
)
from zephyrex.logic.BLL_Auth import UserManager

TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"
PAYLOAD = {"sub": "user-1", "email": "u@example.com", "jti": "jti-1"}


@pytest.fixture
def seen() -> Dict[str, Any]:
    return {}


@pytest.fixture
def tokens(monkeypatch, seen):
    """A token is valid when it is "good"; the revocation check records the
    thread it ran on and is refused for "revoked"."""

    def decode(token: str) -> Dict[str, Any]:
        if token not in ("good", "revoked"):
            raise ValueError("bad token")
        return {**PAYLOAD, "token": token}

    def enforce(payload: Dict[str, Any], model_registry: Any) -> None:
        seen.setdefault("check_threads", []).append(threading.get_ident())
        if payload["token"] == "revoked":
            raise ValueError("revoked")
        from zephyrex.logic.RequestAuth import remember_session

        remember_session(payload["jti"])

    monkeypatch.setattr(UserManager, "_decode_jwt", staticmethod(decode))
    monkeypatch.setattr(
        UserManager, "_enforce_session_not_revoked", staticmethod(enforce)
    )


def _app(seen: Dict[str, Any]) -> FastAPI:
    from zephyrex.logic.RequestAuth import session_verified

    app = FastAPI()
    app.state.model_registry = object()

    @app.get("/probe")
    async def probe() -> Dict[str, Any]:
        seen["loop_thread"] = threading.get_ident()
        return {
            "user": rc.get_request_user(),
            "session_remembered": session_verified("jti-1"),
            "deadline_set": rc.get_request_deadline() is not None,
            "correlation_id": rc.get_correlation_id(),
            "traceparent": _traceparent(),
        }

    @app.get("/late")
    async def late() -> None:
        raise rc.DeadlineExceededError(1234, layer="db")

    app.add_middleware(RequestContextMiddleware)
    return app


def _traceparent() -> Any:
    from zephyrex.lib.ProviderHTTPClient import get_traceparent

    return get_traceparent()


def _client(seen: Dict[str, Any]) -> TestClient:
    return TestClient(_app(seen))


# --- the requester -------------------------------------------------------


def test_a_valid_bearer_sets_the_user(tokens, seen):
    body = _client(seen).get("/probe", headers={"Authorization": "Bearer good"}).json()
    assert body["user"] == {
        "user_id": "user-1",
        "email": "u@example.com",
        "timezone": "UTC",
    }


@pytest.mark.parametrize(
    "authorization",
    ["Bearer forged", "Bearer revoked", "Bearer ", "Basic Z29vZA==", None],
)
def test_no_valid_bearer_leaves_no_user(tokens, seen, authorization):
    headers = {"Authorization": authorization} if authorization else {}
    response = _client(seen).get("/probe", headers=headers)
    assert response.status_code == 200
    assert response.json()["user"] is None


def test_the_revocation_check_runs_off_the_loop(tokens, seen):
    _client(seen).get("/probe", headers={"Authorization": "Bearer good"})
    assert seen["check_threads"]
    assert seen["loop_thread"] not in seen["check_threads"]


def test_the_route_sees_the_session_already_verified(tokens, seen):
    """The auth memo is open around the whole downstream app, so the route's
    auth dependency finds the session checked and does not check it again."""
    body = _client(seen).get("/probe", headers={"Authorization": "Bearer good"}).json()
    assert body["session_remembered"] is True
    assert len(seen["check_threads"]) == 1


def test_nothing_outlives_the_request(tokens, seen):
    from zephyrex.logic.RequestAuth import session_verified

    client = _client(seen)
    client.get(
        "/probe",
        headers={"Authorization": "Bearer good", "traceparent": TRACEPARENT},
    )
    assert session_verified("jti-1") is False
    assert rc.get_request_user() is None
    # The next request without a token starts empty.
    body = client.get("/probe").json()
    assert body["user"] is None and body["session_remembered"] is False
    assert body["traceparent"] is None


# --- deadline, trace and correlation ------------------------------------


def test_a_deadline_header_sets_the_deadline(seen):
    client = _client(seen)
    assert client.get("/probe", headers={"X-Request-Timeout-Ms": "5000"}).json()[
        "deadline_set"
    ]
    for bad in ("soon", ""):
        response = client.get("/probe", headers={"X-Request-Timeout-Ms": bad})
        assert response.status_code == 200
        assert response.json()["deadline_set"] is False


def test_an_exceeded_deadline_answers_504(seen):
    response = _client(seen).get("/late")
    assert response.status_code == 504
    assert response.json() == {"detail": "Request deadline exceeded"}


def test_the_traceparent_is_forwarded_and_names_the_correlation_id(seen):
    body = _client(seen).get("/probe", headers={"traceparent": TRACEPARENT}).json()
    assert body["traceparent"] == TRACEPARENT
    assert body["correlation_id"] == TRACE_ID


@pytest.mark.parametrize(
    "traceparent",
    [
        None,
        "garbage",
        f"00-{'0' * 32}-00f067aa0ba902b7-01",
        "00-not-hex-at-all-xx",
        f"00-{TRACE_ID[:-1]}-00f067aa0ba902b7-01",
    ],
)
def test_otherwise_a_fresh_correlation_id(traceparent):
    value = correlation_id_for(traceparent)
    assert value and value != TRACE_ID and value != "0" * 32


def test_an_uppercase_trace_id_is_accepted_lowercased():
    assert correlation_id_for(f"00-{TRACE_ID.upper()}-00f067aa0ba902b7-01") == (
        TRACE_ID
    )


def test_each_request_gets_its_own_correlation_id(seen):
    client = _client(seen)
    ids = {client.get("/probe").json()["correlation_id"] for _ in range(3)}
    assert len(ids) == 3


# --- lifecycle headers ---------------------------------------------------


def test_a_deprecated_managers_route_carries_deprecation_and_sunset():
    class OldManager:
        deprecated_in = "2026-06-01"
        sunset_in = "2027-01-01"

    app = FastAPI()

    async def legacy() -> Dict[str, str]:
        return {"ok": "yes"}

    legacy._router_mixin_manager = OldManager  # type: ignore[attr-defined]
    app.add_api_route("/legacy", legacy)
    app.add_api_route("/current", lambda: {"ok": "yes"})
    app.add_middleware(RequestContextMiddleware)
    client = TestClient(app)

    old = client.get("/legacy")
    assert old.headers["deprecation"] == "2026-06-01"
    assert old.headers["sunset"] == "2027-01-01"
    current = client.get("/current")
    assert "deprecation" not in current.headers and "sunset" not in current.headers


# --- pure ASGI -----------------------------------------------------------


def test_the_route_runs_in_the_callers_task():
    """No task is spawned per request (BaseHTTPMiddleware ran call_next in
    a task of its own)."""
    tasks: List[Any] = []

    async def inner(scope, receive, send):
        tasks.append(asyncio.current_task())
        await JSONResponse({})(scope, receive, send)

    async def drive() -> None:
        tasks.append(asyncio.current_task())

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            pass

        scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
        await RequestContextMiddleware(inner)(scope, receive, send)

    asyncio.run(drive())
    assert tasks[0] is tasks[1]


def test_other_scopes_pass_straight_through():
    reached: List[str] = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    asyncio.run(
        RequestContextMiddleware(inner)({"type": "websocket"}, None, None)  # type: ignore[arg-type]
    )
    asyncio.run(
        RequestContextMiddleware(inner)({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    )
    assert reached == ["websocket", "lifespan"]

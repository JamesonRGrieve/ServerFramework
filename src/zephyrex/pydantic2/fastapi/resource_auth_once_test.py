# SPDX-License-Identifier: AGPL-3.0-or-later
"""A route's requester is resolved once per request.

Every authenticated route ran the auth provider twice: once in its auth
dependency (``jwt_auth``) and again in the manager factory, so each request
read the requester's users row a second time (SF Logic's trace,
sf-logic-24)."""

from types import SimpleNamespace
from typing import Any, Dict, List, cast

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from zephyrex.lib import AuthProvider
from zephyrex.pydantic2.fastapi.resource import (
    create_manager_factory,
    get_auth_dependency,
)
from zephyrex.pydantic2.fastapi.types import AuthType


class _Manager:
    def __init__(self, requester_id: Any = None, model_registry: Any = None):
        self.requester_id = requester_id


@pytest.fixture
def calls(monkeypatch) -> List[str]:
    """The provider: ``Bearer <id>`` is user ``<id>``, ``Bearer bad`` is
    refused; every call is recorded."""
    seen: List[str] = []

    class Provider:
        @staticmethod
        def auth(model_registry: Any, authorization: str, request: Any) -> Any:
            seen.append(authorization)
            token = authorization[len("Bearer ") :]
            if token == "bad":
                raise HTTPException(status_code=401, detail="Invalid token")
            return SimpleNamespace(id=token)

    monkeypatch.setattr(AuthProvider, "_auth_provider", Provider)
    return seen


def _client(auth_type: AuthType = AuthType.JWT) -> TestClient:
    registry = object()
    app = FastAPI()
    app.state.model_registry = registry
    # A stub, not a whole ManagerContract: the factory only constructs it.
    factory = create_manager_factory(cast(Any, _Manager), registry, auth_type)
    dependency = get_auth_dependency(auth_type)

    @app.get("/probe", dependencies=[dependency] if dependency is not None else [])
    def probe(manager: _Manager = Depends(factory)) -> Dict[str, Any]:
        return {"requester": manager.requester_id}

    return TestClient(app)


def test_one_request_authenticates_once(calls):
    response = _client().get("/probe", headers={"Authorization": "Bearer u1"})
    assert response.json() == {"requester": "u1"}
    assert calls == ["Bearer u1"]


def test_an_api_key_authenticates_once(calls):
    response = _client().get("/probe", headers={"X-API-Key": "k1"})
    assert response.json() == {"requester": "k1"}
    assert calls == ["Bearer k1"]


def test_an_api_key_route_authenticates_once(calls):
    response = _client(AuthType.API_KEY).get("/probe", headers={"X-API-Key": "k1"})
    assert response.json() == {"requester": "k1"}
    assert calls == ["Bearer k1"]


def test_each_request_authenticates_for_itself(calls):
    client = _client()
    assert client.get("/probe", headers={"Authorization": "Bearer u1"}).json() == {
        "requester": "u1"
    }
    assert client.get("/probe", headers={"Authorization": "Bearer u2"}).json() == {
        "requester": "u2"
    }
    assert calls == ["Bearer u1", "Bearer u2"]


def test_two_credentials_are_each_checked(calls):
    """The dependency prefers X-API-Key, the factory the Authorization
    header: a result for one credential is never reused for the other."""
    response = _client().get(
        "/probe", headers={"Authorization": "Bearer u1", "X-API-Key": "k1"}
    )
    assert response.status_code == 200
    assert sorted(calls) == ["Bearer k1", "Bearer u1"]


def test_a_refused_credential_is_refused(calls):
    response = _client().get("/probe", headers={"Authorization": "Bearer bad"})
    assert response.status_code == 401
    assert calls == ["Bearer bad"]


def test_the_factory_called_directly_still_authenticates(calls):
    """CustomRoute calls the factory with the request itself."""
    from starlette.requests import Request

    registry = object()
    factory = create_manager_factory(_Manager, registry, AuthType.JWT)
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"authorization", b"Bearer u1")],
        "query_string": b"",
        "path_params": {},
    }
    request = Request(scope)
    assert factory(request=request).requester_id == "u1"
    assert factory(request=request).requester_id == "u1"
    assert calls == ["Bearer u1"]

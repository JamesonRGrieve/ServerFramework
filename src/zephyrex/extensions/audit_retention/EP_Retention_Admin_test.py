# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for :mod:`endpoints.EP_Retention_Admin` (Item 56 — task 2)."""

from __future__ import annotations

from typing import Any, Dict, List

import pytest
from fastapi import FastAPI, HTTPException, status
from fastapi.testclient import TestClient

from zephyrex.extensions.audit_retention.EP_Retention_Admin import (
    create_retention_admin_router,
    resolve_retention_service_from_registry,
)
from zephyrex.extensions.audit_retention.BLL_RetentionService import RetentionService
from zephyrex.extensions.audit_retention.MemoryHolds import MemoryHolds
from zephyrex.lib.Environment import env
from zephyrex.logic.RequestAuth import (
    ROOT_KEY,
    remember_authentication,
    request_auth_scope,
)


def _service(*held: str, **options: Any) -> RetentionService:
    """A service with a hold in place on each class ``held``."""
    holds = MemoryHolds()
    for name in held:
        holds.place(name, "case", "root")
    return RetentionService(registrations=[], holds=holds, **options)


class _FakePrincipal:
    def __init__(self, user_id: str) -> None:
        self.user_id = user_id


def _make_app(
    retention_service: RetentionService | None = None,
    *,
    admin_principal: Any = None,
    raise_unauthenticated: bool = False,
) -> TestClient:
    def admin_check() -> Any:
        if raise_unauthenticated:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="not authed"
            )
        return admin_principal

    app = FastAPI()

    @app.middleware("http")
    async def signed_in_with_roots_key(request: Any, call_next: Any) -> Any:
        """What the framework's own middleware and auth record."""
        with request_auth_scope():
            remember_authentication(ROOT_KEY, None)
            return await call_next(request)

    router = create_retention_admin_router(
        retention_service=retention_service,
        admin_check=admin_check,
    )
    app.include_router(router)
    return TestClient(app)


def test_post_release_requires_admin_returns_401_when_unauthenticated():
    svc = _service()
    client = _make_app(svc, raise_unauthenticated=True)

    resp = client.post(
        "/admin/retention/legal-hold/release",
        json={"registration_name": "audit_login", "reason": "test"},
    )

    assert resp.status_code == 401


def test_post_release_returns_200_with_event_id_on_success():
    captured: List[Dict[str, Any]] = []
    svc = _service("audit_login", audit_emit=captured.append)
    client = _make_app(svc, admin_principal=_FakePrincipal(env("ROOT_ID")))

    resp = client.post(
        "/admin/retention/legal-hold/release",
        json={"registration_name": "audit_login", "reason": "case closed"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "released"
    assert body["registration_name"] == "audit_login"
    assert isinstance(body["event_id"], str) and body["event_id"]
    assert svc.is_released("audit_login")
    assert len(captured) == 1
    assert captured[0]["event_class"] == "retention_legal_hold_release"
    assert captured[0]["requester_id"] == env("ROOT_ID")
    assert captured[0]["reason"] == "case closed"


def test_post_release_answers_503_and_releases_nothing_when_unaudited():
    def boom(_payload):
        raise RuntimeError("audit pipe broke")

    svc = _service("audit_login", audit_emit=boom)
    client = _make_app(svc, admin_principal=_FakePrincipal(env("ROOT_ID")))

    resp = client.post(
        "/admin/retention/legal-hold/release",
        json={"registration_name": "audit_login", "reason": "case closed"},
    )

    assert resp.status_code == 503, resp.text
    assert "stays in force" in resp.json()["detail"]
    assert "audit_login" not in resp.text
    assert not svc.is_released("audit_login")
    listed = client.get("/admin/retention/legal-hold/release").json()
    assert listed == {"released": [], "total": 0}


def test_get_release_lists_released_registrations():
    svc = _service("a", "b")
    svc.release_legal_hold("a", reason="x", requester_id=env("ROOT_ID"))
    svc.release_legal_hold("b", reason="y", requester_id=env("ROOT_ID"))
    client = _make_app(svc, admin_principal=_FakePrincipal(env("ROOT_ID")))

    resp = client.get("/admin/retention/legal-hold/release")

    assert resp.status_code == 200
    body = resp.json()
    assert sorted(body["released"]) == ["a", "b"]
    assert body["total"] == 2


def test_delete_release_reengages_hold():
    svc = _service("audit_x")
    svc.release_legal_hold("audit_x", reason="r", requester_id=env("ROOT_ID"))
    client = _make_app(svc, admin_principal=_FakePrincipal(env("ROOT_ID")))

    resp = client.delete("/admin/retention/legal-hold/release/audit_x")

    assert resp.status_code == 200
    assert resp.json()["status"] == "reengaged"
    assert not svc.is_released("audit_x")


def test_delete_release_404_when_not_released():
    svc = _service()
    client = _make_app(svc, admin_principal=_FakePrincipal(env("ROOT_ID")))

    resp = client.delete("/admin/retention/legal-hold/release/nope")

    assert resp.status_code == 404


def test_post_release_validates_body():
    svc = _service()
    client = _make_app(svc, admin_principal=_FakePrincipal(env("ROOT_ID")))

    resp = client.post(
        "/admin/retention/legal-hold/release",
        json={"registration_name": "", "reason": ""},
    )

    # Empty required fields fail pydantic min_length validation -> a
    # deterministic 422 (not the endpoint's own 400). Pin it and assert the
    # validation error actually names the offending field.
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert any(err.get("loc", [])[-1] == "registration_name" for err in detail)


def test_resolver_pulls_service_from_registry():
    """Smoke test for ``resolve_retention_service_from_registry``."""
    from zephyrex.extensions.audit_retention.BLL_RetentionService import (
        make_retention_scheduled_service,
    )
    from zephyrex.logic.AbstractService import ServiceRegistry

    scheduled = make_retention_scheduled_service(
        service_id="retention-admin-resolver-test",
        interval_seconds=86400,
        registrations=[],
    )
    ServiceRegistry.register("retention-admin-resolver-test", scheduled)
    try:
        resolver = resolve_retention_service_from_registry(
            "retention-admin-resolver-test"
        )
        resolved = resolver()
        assert isinstance(resolved, RetentionService)
        assert resolved is scheduled.retention_service
    finally:
        ServiceRegistry._services.pop("retention-admin-resolver-test", None)


def test_factory_requires_service_or_resolver():
    with pytest.raises(ValueError):
        create_retention_admin_router()


def test_router_with_resolver_returns_503_when_unresolved():
    def resolver():
        return None

    app = FastAPI()
    router = create_retention_admin_router(
        retention_service_resolver=resolver,
        admin_check=lambda: _FakePrincipal(env("ROOT_ID")),
    )
    app.include_router(router)
    client = TestClient(app)

    resp = client.get("/admin/retention/legal-hold/release")

    assert resp.status_code == 503


def _default_guarded(model_registry: Any) -> TestClient:
    """The router with no ``admin_check``: the default guard."""
    app = FastAPI()
    app.state.model_registry = model_registry
    app.include_router(create_retention_admin_router(retention_service=_service()))
    return TestClient(app)


class TestTheDefaultGuard:
    """Releasing a legal hold is the operator's act: by default the router
    serves ROOT and SYSTEM only (it refused everyone, signed in or not)."""

    def test_an_unsigned_caller_is_refused(self, server: Any, model_registry: Any):
        got = _default_guarded(model_registry).get(
            "/admin/retention/legal-hold/release"
        )
        assert got.status_code == 401

    def test_a_signed_in_user_is_forbidden(
        self, server: Any, model_registry: Any, admin_a: Any
    ):
        got = _default_guarded(model_registry).get(
            "/admin/retention/legal-hold/release",
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert got.status_code == 403

    def test_the_server_is_served(
        self, server: Any, model_registry: Any, monkeypatch: pytest.MonkeyPatch
    ):
        import uuid

        system_key = f"system-{uuid.uuid4()}"
        monkeypatch.setenv("SYSTEM_API_KEY", system_key)
        got = _default_guarded(model_registry).get(
            "/admin/retention/legal-hold/release",
            headers={"Authorization": f"Bearer {system_key}"},
        )
        assert got.status_code == 200, got.text
        assert got.json() == {"released": [], "total": 0}

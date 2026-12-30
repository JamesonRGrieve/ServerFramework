# SPDX-License-Identifier: AGPL-3.0-or-later
"""An extension's ``routers()`` hook, through a real app.

The app mounts what each loaded extension's hook returns, and nothing for an
extension it did not load. Webhooks serves ``/webhook``, a public surface
that takes signed bodies only; audit_retention serves its legal-hold admin
routes only when ``AUDIT_RETENTION_SERVICE_ID`` names the retention service,
and only to ROOT and SYSTEM."""

import hashlib
import hmac
import json
import os
import uuid
from typing import Any, Iterator, List, Set, Tuple

import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

SECRET = "a-webhook-secret-of-some-length"
BODY_CAP = 4096

WEBHOOK_ROUTES = {
    ("POST", "/webhook/{extension}/{provider}"),
    ("POST", "/webhook/{extension}/{provider}/{event}"),
}
RETENTION_ROUTES = {
    ("POST", "/admin/retention/legal-hold/release"),
    ("DELETE", "/admin/retention/legal-hold/release/{registration_name}"),
    ("GET", "/admin/retention/legal-hold/release"),
    ("GET", "/admin/retention/legal-hold"),
    ("POST", "/admin/retention/legal-hold"),
    ("GET", "/admin/retention/policy"),
    ("GET", "/admin/retention/archive"),
    ("POST", "/admin/retention/archive/{archive_id}/verify"),
}


def _routes(app: Any) -> Set[Tuple[str, str]]:
    """Every (method, full path) the app serves. ``app.routes`` holds the
    included routers, not their routes: the contexts carry the full path."""
    found = set()
    for context in iter_route_contexts(app.routes):
        for method in getattr(context.route, "methods", None) or ():
            found.add((method, str(context.path)))
    # The walk reached the app's own routes, so an absence below means
    # something.
    assert ("GET", "/health") in found
    return found


def _app(
    request,
    tmp_path_factory,
    name: str,
    extensions: str,
    seeded: bool = False,
    **environment: str,
):
    """An app with ``extensions`` loaded, its environment kept for the
    module: the body cap is read when the middleware stack is first built,
    at the first request."""
    from zephyrex.lib.Environment import refresh_settings
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    patch = pytest.MonkeyPatch()
    # Finalizers run last-in first-out: the environment is restored, then
    # the settings read again from it, so no later module sees this one's.
    request.addfinalizer(refresh_settings)
    request.addfinalizer(patch.undo)
    patch.setenv("DATABASE_TYPE", "sqlite")
    patch.setenv("SEED_DATA", "true" if seeded else "false")
    patch.setenv("DATABASE_NAME", f"routers_{name}_{worker}_{os.getpid()}")
    patch.setenv("DATABASE_PATH", str(tmp_path_factory.mktemp(f"routers_{name}")))
    for key, value in environment.items():
        patch.setenv(key, value)
    refresh_settings()
    prepare_test_registry()
    return build_for(
        request,
        extensions=extensions,
        db_prefix=f"routers_{name}.{worker}.{os.getpid()}",
    )


@pytest.fixture(scope="module")
def plain_app(request, tmp_path_factory):
    """Neither webhooks nor audit_retention loaded."""
    return _app(request, tmp_path_factory, "plain", "metadata")


@pytest.fixture(scope="module")
def hooks_app(request, tmp_path_factory):
    """Webhooks (with email's providers) and audit_retention loaded, the
    retention service id left unset."""
    return _app(
        request,
        tmp_path_factory,
        "hooks",
        "webhooks,email,audit_retention",
        AUDIT_RETENTION_SERVICE_ID="",
        MAX_REQUEST_BODY_BYTES=str(BODY_CAP),
        STALWART_WEBHOOK_SECRET=SECRET,
    )


@pytest.fixture(scope="module")
def retention_app(request, tmp_path_factory):
    """audit_retention loaded and configured; no such service registered.
    With the core companions and seed data, so a user can sign in."""
    from zephyrex.testing.fixtures import CORE_COMPANION_EXTENSIONS

    return _app(
        request,
        tmp_path_factory,
        "retention",
        ",".join((*CORE_COMPANION_EXTENSIONS, "audit_retention")),
        seeded=True,
        AUDIT_RETENTION_SERVICE_ID="retention-test-not-registered",
    )


class TestOnlyLoadedExtensionsServeRouters:
    def test_an_extension_not_loaded_mounts_nothing(self, plain_app):
        routes = _routes(plain_app)
        assert not routes & WEBHOOK_ROUTES
        assert not routes & RETENTION_ROUTES
        assert not any(path.startswith("/webhook") for _, path in routes)

    def test_webhooks_loaded_mounts_the_webhook_routes(self, hooks_app):
        assert WEBHOOK_ROUTES <= _routes(hooks_app)

    def test_retention_unconfigured_mounts_no_admin_route(self, hooks_app):
        routes = _routes(hooks_app)
        assert not routes & RETENTION_ROUTES
        assert not any(path.startswith("/admin/retention") for _, path in routes)

    def test_retention_configured_mounts_its_admin_routes(self, retention_app):
        assert RETENTION_ROUTES <= _routes(retention_app)


class TestTheRetentionRoutesAreTheOperators:
    @pytest.fixture(scope="class")
    def client(self, retention_app) -> TestClient:
        return TestClient(retention_app)

    def test_anonymous_is_401(self, client):
        for method, path in (
            ("GET", "/admin/retention/legal-hold/release"),
            ("POST", "/admin/retention/legal-hold/release"),
            ("DELETE", "/admin/retention/legal-hold/release/anything"),
        ):
            response = client.request(
                method, path, json={"registration_name": "x", "reason": "y"}
            )
            assert response.status_code == 401, (method, path, response.text)

    def test_a_signed_in_user_who_is_not_the_operator_is_403(self, client):
        from zephyrex.testing.factories import create_user

        user = create_user(client)
        headers = {"Authorization": f"Bearer {user.jwt}"}
        listing = client.get("/admin/retention/legal-hold/release", headers=headers)
        assert listing.status_code == 403, listing.text
        release = client.post(
            "/admin/retention/legal-hold/release",
            headers=headers,
            json={"registration_name": "x", "reason": "y"},
        )
        assert release.status_code == 403, release.text


@pytest.fixture
def delivered() -> Iterator[List[Any]]:
    from zephyrex.extensions.email.EXT_EMail import (
        subscribe_email_delivery,
        unsubscribe_email_delivery,
    )

    events: List[Any] = []

    async def record(event: Any) -> None:
        events.append(event)

    subscribe_email_delivery(record)
    try:
        yield events
    finally:
        unsubscribe_email_delivery(record)


def _signed(body: bytes) -> dict:
    return {
        "X-Stalwart-Signature": hmac.new(
            SECRET.encode(), body, hashlib.sha256
        ).hexdigest(),
        "content-type": "application/json",
    }


def _bounce() -> bytes:
    # A fresh id, so no other test has sent this body already.
    return json.dumps(
        {"event": "bounce", "rcpt": "a@example.org", "id": uuid.uuid4().hex}
    ).encode()


class TestTheMountedWebhookTakesSignedBodiesOnly:
    @pytest.fixture(scope="class")
    def client(self, hooks_app) -> TestClient:
        return TestClient(hooks_app)

    def test_every_registered_provider_refuses_an_unsigned_body(self, hooks_app):
        """Each provider registered for inbound webhooks verifies: an empty,
        unsigned delivery is refused, and none falls back to a verifier
        that is not implemented."""
        from zephyrex.extensions.webhooks.BLL_Webhooks import _PROVIDER_CLASSES

        # The registry is the process's: other modules' test providers may
        # be in it. Only the extensions this app loaded are its surface.
        loaded = hooks_app.state.model_registry.extension_registry.extension_names
        registered = sorted(key for key in _PROVIDER_CLASSES if key[0] in loaded)
        assert ("email", "stalwart") in registered
        unverified = []
        for extension, provider in registered:
            verify = getattr(
                _PROVIDER_CLASSES[(extension, provider)], "verify_signature", None
            )
            try:
                accepted = verify is not None and bool(verify({}, b""))
            except NotImplementedError:
                accepted = True
            except Exception:  # noqa: BLE001 - the router answers a raise 401
                accepted = False
            if accepted:
                unverified.append(f"{extension}/{provider}")
        assert unverified == []

    def test_an_unsigned_body_is_401_and_nothing_is_dispatched(self, client, delivered):
        response = client.post(
            "/webhook/email/stalwart/bounce",
            content=_bounce(),
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 401
        assert delivered == []

    def test_a_badly_signed_body_is_401_and_nothing_is_dispatched(
        self, client, delivered
    ):
        body = _bounce()
        headers = _signed(b"another body")
        response = client.post(
            "/webhook/email/stalwart/bounce", content=body, headers=headers
        )
        assert response.status_code == 401
        assert delivered == []

    def test_a_signed_body_is_dispatched_once_and_its_replay_acknowledged(
        self, client, delivered
    ):
        body = _bounce()
        first = client.post(
            "/webhook/email/stalwart/bounce", content=body, headers=_signed(body)
        )
        assert first.status_code == 200, first.text
        assert len(delivered) == 1
        replay = client.post(
            "/webhook/email/stalwart/bounce", content=body, headers=_signed(body)
        )
        assert replay.status_code == 200
        assert len(delivered) == 1

    def test_an_unknown_extension_or_provider_is_404(self, client, delivered):
        for path in ("/webhook/nothing/here", "/webhook/email/nobody/bounce"):
            body = _bounce()
            response = client.post(path, content=body, headers=_signed(body))
            assert response.status_code == 404, (path, response.text)
        assert delivered == []

    def test_a_body_over_the_cap_is_413_and_nothing_is_dispatched(
        self, client, delivered
    ):
        body = json.dumps({"event": "bounce", "pad": "x" * BODY_CAP}).encode()
        response = client.post(
            "/webhook/email/stalwart/bounce", content=body, headers=_signed(body)
        )
        assert response.status_code == 413
        assert delivered == []

    def test_one_address_is_held_to_its_rate(self, client):
        from zephyrex.lib import InboundSecurity

        before = InboundSecurity._rate_limit_counter
        InboundSecurity.set_rate_limit_counter(InboundSecurity._InMemoryCounter())
        try:
            statuses = [
                client.post("/webhook/nothing/here", content=b"{}").status_code
                for _ in range(101)
            ]
        finally:
            InboundSecurity.set_rate_limit_counter(before)
        assert set(statuses[:100]) == {404}
        assert statuses[100] == 429

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the webhooks extension router and registry."""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zephyrex.extensions.webhooks import (
    WEBHOOK_REGISTRY,
    WebhookContext,
    create_webhook_router,
    reset_replay_cache_for_test,
    webhook_handler,
)
from zephyrex.extensions.webhooks.BLL_Webhooks import _PROVIDER_CLASSES


class _FakeProvider:
    accept_signatures: bool = True

    @staticmethod
    def verify_signature(headers, body) -> bool:
        return _FakeProvider.accept_signatures


class _FakeExtension:
    extension_name = "fakepay"
    PRV_Stripe = _FakeProvider


@pytest.fixture(autouse=True)
def _reset_registry():
    """Each test starts from an empty registry, and the process's own
    registrations are put back after it: extensions register their handlers
    once, at import, so a registry left empty would leave every later test
    in this process (the email delivery webhooks') a route that verifies a
    delivery and then answers 200 with no handler to take it."""
    registered = dict(WEBHOOK_REGISTRY)
    providers = dict(_PROVIDER_CLASSES)
    WEBHOOK_REGISTRY.clear()
    reset_replay_cache_for_test()
    _FakeProvider.accept_signatures = True
    yield
    WEBHOOK_REGISTRY.clear()
    WEBHOOK_REGISTRY.update(registered)
    _PROVIDER_CLASSES.clear()
    _PROVIDER_CLASSES.update(providers)
    reset_replay_cache_for_test()


def _client(raise_server_exceptions: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(create_webhook_router())
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


@pytest.mark.unit
def test_handler_registers_in_registry():
    @webhook_handler(_FakeExtension, provider="stripe", event="customer.updated")
    def handle(ctx: WebhookContext) -> None:
        return None

    assert ("fakepay", "stripe", "customer.updated") in WEBHOOK_REGISTRY


@pytest.mark.unit
def test_dispatch_invokes_handler_and_passes_context():
    seen: dict = {}

    @webhook_handler(_FakeExtension, provider="stripe", event="customer.updated")
    def handle(ctx: WebhookContext) -> None:
        seen["payload"] = ctx.payload
        seen["event"] = ctx.event_name

    client = _client()
    r = client.post(
        "/webhook/fakepay/stripe/customer.updated",
        json={"id": "cus_1"},
    )
    assert r.status_code == 200
    assert seen["payload"] == {"id": "cus_1"}
    assert seen["event"] == "customer.updated"


@pytest.mark.unit
def test_signature_failure_returns_401():
    @webhook_handler(_FakeExtension, provider="stripe", event="customer.updated")
    def handle(ctx: WebhookContext) -> None:
        raise AssertionError("must not be called on bad signature")

    _FakeProvider.accept_signatures = False
    client = _client()
    r = client.post(
        "/webhook/fakepay/stripe/customer.updated",
        json={"id": "cus_2"},
    )
    assert r.status_code == 401


@pytest.mark.unit
def test_unrecognized_event_returns_200_without_handler():
    @webhook_handler(_FakeExtension, provider="stripe", event="customer.deleted")
    def handle(ctx: WebhookContext) -> None:
        raise AssertionError("must not be called for unrecognized event")

    client = _client()
    r = client.post(
        "/webhook/fakepay/stripe/customer.created",
        json={"id": "cus_3"},
    )
    assert r.status_code == 200


@pytest.mark.unit
def test_missing_verify_signature_returns_503():
    """A registered provider that doesn't expose verify_signature is a
    misconfiguration, not a signature mismatch — surface it as 503 so
    operators can distinguish "provider unsafe" from "request invalid"."""

    class _ExtensionWithoutVerify:
        extension_name = "noverify"

        class PRV_Stripe:
            pass

    @webhook_handler(
        _ExtensionWithoutVerify, provider="stripe", event="customer.updated"
    )
    def handle(ctx: WebhookContext) -> None:
        raise AssertionError("must not be called when signature isn't configured")

    client = _client()
    r = client.post(
        "/webhook/noverify/stripe/customer.updated",
        json={"id": "cus_no_sig"},
    )
    assert r.status_code == 503


@pytest.mark.unit
def test_unknown_extension_returns_404():
    """An unknown (extension, provider) is rejected with 404, not 200.
    The previous behaviour turned the endpoint into an extension-discovery
    oracle: an attacker could probe the deployment without crossing a
    signature check."""
    client = _client()
    r = client.post(
        "/webhook/unknown_extension/some_provider/some_event",
        json={"id": "cus_unknown"},
    )
    assert r.status_code == 404


@pytest.mark.unit
def test_replay_protection_rejects_stale_timestamp():
    class _ReplayProvider:
        replay_window_seconds = 60
        accept_signatures = True

        @staticmethod
        def verify_signature(headers, body) -> bool:
            return True

        @staticmethod
        def extract_replay_keys(headers, body):
            return (int(headers.get("x-ts", "0")), headers.get("x-nonce", ""))

    class _ReplayExtension:
        extension_name = "replay_ext"
        PRV_Stripe = _ReplayProvider

    @webhook_handler(_ReplayExtension, provider="stripe", event="evt")
    def handle(ctx: WebhookContext) -> None:
        return None

    client = _client()
    stale_ts = int(time.time()) - 3600
    r = client.post(
        "/webhook/replay_ext/stripe/evt",
        json={"id": "x"},
        headers={"X-Ts": str(stale_ts), "X-Nonce": "n1"},
    )
    assert r.status_code == 401
    assert r.json() == {"detail": "Replay rejected"}


@pytest.mark.unit
def test_a_signed_duplicate_is_acknowledged_and_not_processed_again():
    class _ReplayProvider:
        replay_window_seconds = 60

        @staticmethod
        def verify_signature(headers, body) -> bool:
            return True

        @staticmethod
        def extract_replay_keys(headers, body):
            return (int(headers.get("x-ts", "0")), headers.get("x-nonce", ""))

    class _ReplayExtension:
        extension_name = "replay_ext2"
        PRV_Stripe = _ReplayProvider

    processed: list = []

    @webhook_handler(_ReplayExtension, provider="stripe", event="evt")
    def handle(ctx: WebhookContext) -> None:
        processed.append(ctx.payload)

    client = _client()
    fresh_ts = int(time.time())
    headers = {"X-Ts": str(fresh_ts), "X-Nonce": "same-nonce"}
    r1 = client.post(
        "/webhook/replay_ext2/stripe/evt", json={"id": "x"}, headers=headers
    )
    assert r1.status_code == 200
    # The provider lost the 200 and retries: acknowledged (or it retries
    # until it gives up), but processed once.
    r2 = client.post(
        "/webhook/replay_ext2/stripe/evt", json={"id": "x"}, headers=headers
    )
    assert r2.status_code == 200
    assert processed == [{"id": "x"}]


class _NonceProvider:
    replay_window_seconds = 60
    accept_signatures = True

    @staticmethod
    def verify_signature(headers, body) -> bool:
        return _NonceProvider.accept_signatures

    @staticmethod
    def extract_replay_keys(headers, body):
        return (int(headers.get("x-ts", "0")), headers.get("x-nonce", ""))


class _NonceExtension:
    extension_name = "nonce_ext"
    PRV_Stripe = _NonceProvider


@pytest.fixture
def nonce_signatures():
    _NonceProvider.accept_signatures = True
    yield _NonceProvider
    _NonceProvider.accept_signatures = True


def _fresh(nonce: str) -> dict:
    return {"X-Ts": str(int(time.time())), "X-Nonce": nonce}


@pytest.mark.unit
def test_a_replay_with_a_bad_signature_is_refused(nonce_signatures):
    processed: list = []

    @webhook_handler(_NonceExtension, provider="stripe", event="evt")
    def handle(ctx: WebhookContext) -> None:
        processed.append(ctx.payload)

    client = _client()
    headers = _fresh("seen")
    assert (
        client.post("/webhook/nonce_ext/stripe/evt", json={"a": 1}, headers=headers)
    ).status_code == 200
    nonce_signatures.accept_signatures = False
    forged = client.post(
        "/webhook/nonce_ext/stripe/evt", json={"a": 2}, headers=headers
    )
    assert forged.status_code == 401
    assert processed == [{"a": 1}]


@pytest.mark.unit
def test_a_delivery_whose_handler_failed_is_processed_on_retry(nonce_signatures):
    attempts: list = []

    @webhook_handler(_NonceExtension, provider="stripe", event="evt")
    def handle(ctx: WebhookContext) -> None:
        attempts.append(ctx.payload)
        if len(attempts) == 1:
            raise RuntimeError("database at /var/lib/secret unavailable")

    client = _client(raise_server_exceptions=False)
    headers = _fresh("retried")
    failed = client.post(
        "/webhook/nonce_ext/stripe/evt", json={"a": 1}, headers=headers
    )
    assert failed.status_code == 500
    assert "secret" not in failed.text
    retried = client.post(
        "/webhook/nonce_ext/stripe/evt", json={"a": 1}, headers=headers
    )
    assert retried.status_code == 200
    assert len(attempts) == 2


@pytest.mark.unit
def test_an_unsigned_body_is_never_parsed(monkeypatch):
    from zephyrex.extensions.webhooks import EP_Webhooks

    parsed: list = []
    real = EP_Webhooks.parse_payload

    def recording(body):
        parsed.append(body)
        return real(body)

    monkeypatch.setattr(EP_Webhooks, "parse_payload", recording)

    @webhook_handler(_FakeExtension, provider="stripe", event="evt")
    def handle(ctx: WebhookContext) -> None:
        return None

    _FakeProvider.accept_signatures = False
    r = _client().post("/webhook/fakepay/stripe/evt", content=b'{"deep": [[[[1]]]]}')
    assert r.status_code == 401
    assert parsed == []

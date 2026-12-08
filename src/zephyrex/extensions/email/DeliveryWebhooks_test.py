# SPDX-License-Identifier: AGPL-3.0-or-later
"""A provider's delivery webhooks, through the framework's webhook router.

Stalwart, Proxmox Mail Gateway and SMTP2Go sign a delivery over its body
only: no signed timestamp or nonce. A captured delivery is accepted once;
sent again, signature and all, it is refused and its events are not
repeated. Each provider's signing secret is a declared setting, stored as a
secret."""

import hashlib
import hmac
import json
import uuid
from typing import Any, Callable, Dict, Iterator, List, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zephyrex.extensions.email.EXT_EMail import (
    subscribe_email_delivery,
    unsubscribe_email_delivery,
)
from zephyrex.extensions.email.PRV_ProxmoxMailGateway_EMail import (
    ProxmoxMailGatewayProvider,
)
from zephyrex.extensions.email.PRV_SendGrid_EMail import SendgridProvider
from zephyrex.extensions.email.PRV_SMTP2Go_EMail import Smtp2goProvider
from zephyrex.extensions.email.PRV_Stalwart_EMail import StalwartProvider
from zephyrex.extensions.webhooks import create_webhook_router

SECRET = "a-webhook-secret-of-some-length"


def hex_hmac(body: bytes) -> str:
    return hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


# provider, environment variable, path event, signed headers for a body.
SIGNERS: List[Tuple[Any, str, str, Callable[[bytes], Dict[str, str]]]] = [
    (
        StalwartProvider,
        "STALWART_WEBHOOK_SECRET",
        "bounce",
        lambda body: {"X-Stalwart-Signature": hex_hmac(body)},
    ),
    (
        ProxmoxMailGatewayProvider,
        "PMG_WEBHOOK_SECRET",
        "bounce",
        lambda body: {"X-PMG-Signature": "sha256=" + hex_hmac(body)},
    ),
    (
        Smtp2goProvider,
        "SMTP2GO_WEBHOOK_SECRET",
        "bounce",
        lambda body: {"Authorization": f"Bearer {SECRET}"},
    ),
]
IDS = [signer[0].name for signer in SIGNERS]


@pytest.fixture
def delivered() -> Iterator[List[Any]]:
    events: List[Any] = []

    async def record(event: Any) -> None:
        events.append(event)

    subscribe_email_delivery(record)
    try:
        yield events
    finally:
        unsubscribe_email_delivery(record)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(create_webhook_router())
    return TestClient(app)


@pytest.mark.parametrize("provider,variable,event,sign", SIGNERS, ids=IDS)
class TestABodySignedDeliveryIsTakenOnce:
    def _post(self, client: TestClient, provider: Any, event: str, body: bytes, sign):
        return client.post(
            f"/webhook/email/{provider.name}/{event}",
            content=body,
            headers={**sign(body), "content-type": "application/json"},
        )

    def test_a_replayed_delivery_is_acknowledged_and_not_repeated(
        self, monkeypatch, client, delivered, provider, variable, event, sign
    ):
        """A replay of a delivery already taken is answered 200, so the
        provider stops retrying, and is never processed again (the inbound
        webhook route acknowledges duplicates: f0bbc78b)."""
        monkeypatch.setenv(variable, SECRET)
        # A fresh id, so no other test has sent this body already.
        body = json.dumps(
            {"event": "bounce", "rcpt": "a@example.org", "id": uuid.uuid4().hex}
        ).encode()
        assert self._post(client, provider, event, body, sign).status_code == 200
        assert len(delivered) == 1
        replay = self._post(client, provider, event, body, sign)
        assert replay.status_code == 200
        assert len(delivered) == 1

    def test_a_different_delivery_is_still_taken(
        self, monkeypatch, client, delivered, provider, variable, event, sign
    ):
        monkeypatch.setenv(variable, SECRET)
        for n in range(2):
            body = json.dumps(
                {"event": "bounce", "rcpt": f"{n}@example.org", "id": uuid.uuid4().hex}
            ).encode()
            assert self._post(client, provider, event, body, sign).status_code == 200
        assert len(delivered) == 2


@pytest.mark.parametrize(
    "provider,variable",
    [(signer[0], signer[1]) for signer in SIGNERS]
    + [(SendgridProvider, "SENDGRID_WEBHOOK_SECRET")],
    ids=IDS + ["sendgrid"],
)
def test_the_signing_secret_is_a_declared_secret_setting(provider, variable):
    (declared,) = [d for d in provider.instance_settings if d.env == variable]
    assert declared.secret
    assert variable in provider._env

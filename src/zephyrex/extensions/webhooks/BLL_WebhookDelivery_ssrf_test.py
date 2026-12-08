# SPDX-License-Identifier: AGPL-3.0-or-later
"""Webhook targets are users' and teams' URLs: delivery reaches them only
through ProviderHTTPClient's guarded, pinned client, never the server's own
network.

The client side checks only that a target is http(s) with a host and no
credentials, so the server's delivery path is the whole protection. These
tests run the real poster (``_default_http_post``) with the guard on: the
cloud metadata address, localhost, and a public name that answers loopback
at connect are each refused, and a loopback listener is never reached.
Redirects are not followed (a 3xx is a failed attempt), so no hop escapes
the check."""

from __future__ import annotations

from typing import Iterator

import httpx
import pytest

from zephyrex.extensions.email.PinnedMail_test import Listener
from zephyrex.extensions.webhooks import BLL_WebhookDelivery as delivery_module
from zephyrex.extensions.webhooks.BLL_WebhookDelivery import _default_http_post
from zephyrex.lib import ProviderHTTPClient as guard
from zephyrex.lib.ProviderHTTPClient import (
    SSRFGuardError,
    _shared_clients,
    _shared_sync_clients,
    _shared_unbound_clients,
)
from zephyrex.lib.ProviderHTTPClient_pinned_test import PUBLIC, Resolver

BODY = b'{"event": "x"}'


@pytest.fixture(autouse=True)
def guarded(monkeypatch) -> Iterator[None]:
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    # TEST-NET-3 counted as public: nothing answers there.
    monkeypatch.setattr(
        guard,
        "_BLOCKED_V4_NETWORKS",
        tuple(
            net for net in guard._BLOCKED_V4_NETWORKS if str(net) != "203.0.113.0/24"
        ),
    )
    monkeypatch.setattr(delivery_module, "DELIVERY_TIMEOUT_SECONDS", 1.0)
    for pool in (_shared_clients, _shared_unbound_clients, _shared_sync_clients):
        pool.clear()
    yield
    for pool in (_shared_clients, _shared_unbound_clients, _shared_sync_clients):
        pool.clear()


@pytest.fixture
def listener() -> Iterator[Listener]:
    served = Listener()
    yield served
    served.close()


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://localhost:{port}/hook",
        "http://127.0.0.1:{port}/hook",
    ],
)
async def test_a_webhook_to_the_servers_network_is_refused(target, listener):
    with pytest.raises(SSRFGuardError):
        await _default_http_post(
            target.format(port=listener.port), content=BODY, headers={}
        )
    assert listener.seen(timeout=0.3) == 0


async def test_a_name_answering_loopback_at_connect_is_refused(listener, monkeypatch):
    Resolver(monkeypatch, {"hooks.example.test": ["127.0.0.1"]})
    with pytest.raises(SSRFGuardError, match="blocked address 127.0.0.1"):
        await _default_http_post(
            f"http://hooks.example.test:{listener.port}/hook", content=BODY, headers={}
        )
    assert listener.seen(timeout=0.3) == 0


async def test_a_rebinding_name_is_connected_only_where_it_was_checked(
    listener, monkeypatch, offline
):
    """Public to the first lookup, loopback to the next: the one lookup the
    pinned connect makes is the one it connects to, so the loopback answer
    is never used. The connect goes to the public address, which the test
    guard refuses before anything leaves; its record names the address."""
    resolver = Resolver(monkeypatch, {"rebind.example.test": [PUBLIC, "127.0.0.1"]})
    try:
        with pytest.raises((httpx.ConnectError, httpx.ConnectTimeout)):
            await _default_http_post(
                f"http://rebind.example.test:{listener.port}/hook",
                content=BODY,
                headers={},
            )
        assert resolver.lookups == {"rebind.example.test": 1}
        assert listener.seen(timeout=0.3) == 0
        assert [address[0] for address in offline] == [PUBLIC]
    finally:
        offline.clear()  # the refused connect was this test's to make


async def test_a_redirect_is_not_followed(monkeypatch, local_http_server):
    """A public endpoint answering 302 to the metadata address: the 302 is
    the answer (a failed attempt), never a second request."""
    monkeypatch.setattr(
        guard,
        "_BLOCKED_V4_NETWORKS",
        tuple(net for net in guard._BLOCKED_V4_NETWORKS if str(net) != "127.0.0.0/8"),
    )
    server = local_http_server(
        {"/hook": (302, {"Location": "http://169.254.169.254/latest/"}, b"")},
        allow=False,
    )
    response = await _default_http_post(
        f"{server.base_url}/hook", content=BODY, headers={}
    )
    assert response.status_code == 302
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1/hook",
        "http://localhost:8080/hook",
        "http://[::1]/hook",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/hook",
    ],
)
def test_a_subscription_to_an_internal_address_is_refused(target):
    """Refused when the subscription is written, not only at each delivery:
    a subscription it would never deliver to only probed the network and
    filled the queue with retries."""
    from fastapi import HTTPException

    from zephyrex.extensions.webhooks.BLL_WebhookDelivery import checked_target_url

    with pytest.raises(HTTPException) as refused:
        checked_target_url(target)
    assert refused.value.status_code == 422
    assert target not in str(refused.value.detail)


def test_a_subscription_to_a_name_is_not_resolved_when_written(monkeypatch):
    import socket

    from zephyrex.extensions.webhooks.BLL_WebhookDelivery import checked_target_url

    def no_lookup(*_a, **_kw):
        raise AssertionError("a subscription's host was resolved when written")

    monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
    assert (
        checked_target_url("https://hooks.example.com/in")
        == "https://hooks.example.com/in"
    )

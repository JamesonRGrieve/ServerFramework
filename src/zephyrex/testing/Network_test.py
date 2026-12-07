# SPDX-License-Identifier: AGPL-3.0-or-later
"""The stand-in upstream: what it answers, what it records, and that a
request nobody declared fails rather than reaching the network."""

import base64

import httpx
import pytest

from zephyrex.testing.network import (  # noqa: F401 - stand_in is a fixture
    LIVE,
    StandIn,
    carries,
    live,
    stand_in,
)


def test_the_longest_matching_path_answers_each_time():
    server = StandIn()
    server.on("api.example.com", httpx.Response(200, json={"at": "root"}))
    server.on("api.example.com", httpx.Response(201, json={"at": "v1"}), path="/v1")
    with httpx.Client(transport=httpx.MockTransport(server.answer)) as client:
        assert client.get("https://api.example.com/v1/x").json() == {"at": "v1"}
        assert client.get("https://api.example.com/v1/x").json() == {"at": "v1"}
        assert client.get("https://api.example.com/other").json() == {"at": "root"}
    assert server.hosts == ["api.example.com"] * 3


def test_a_request_no_route_answers_is_refused_and_recorded():
    server = StandIn()
    with pytest.raises(httpx.ConnectError):
        server.answer(httpx.Request("GET", "https://elsewhere.example.com/x"))
    assert server.unanswered == ["GET elsewhere.example.com/x"]


async def test_a_provider_client_is_answered_by_the_stand_in(stand_in):
    from zephyrex.lib.ProviderHTTPClient import ClientPolicy, ProviderHTTPClient

    stand_in.on("api.example.com", httpx.Response(200, json={"ok": True}))
    client = ProviderHTTPClient(policy=ClientPolicy(timeout=5), provider_name="t")
    assert await client.get("https://api.example.com/v1") == {"ok": True}
    assert stand_in.to("api.example.com")[0].url.path == "/v1"


def test_a_secret_is_found_in_basic_credentials_a_header_or_the_url():
    encoded = base64.b64encode(b"id:s3cret").decode()
    basic = httpx.Request(
        "GET", "https://a.example.com/", headers={"Authorization": f"Basic {encoded}"}
    )
    assert carries(basic, "s3cret")
    assert carries(httpx.Request("GET", "https://a.example.com/?key=s3cret"), "s3cret")
    assert not carries(httpx.Request("GET", "https://a.example.com/"), "s3cret")


def test_live_calls_are_skipped_unless_asked_for(monkeypatch):
    monkeypatch.delenv(LIVE, raising=False)
    assert live("https://a.example.com").args[0] is True
    monkeypatch.setenv(LIVE, "1")
    assert live("https://a.example.com").args[0] is False

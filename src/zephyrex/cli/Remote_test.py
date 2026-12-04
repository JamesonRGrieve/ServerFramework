# SPDX-License-Identifier: AGPL-3.0-or-later
"""``--remote`` sends the root key, so it travels only over https, or over
plain http to this machine (security audit, 2026-12-04)."""

from __future__ import annotations

from typing import Any, List

import httpx
import pytest

from zephyrex.cli.Context import CLIError, ExitCode
from zephyrex.cli.Remote import RemoteClient

KEY = "root-key-for-test"

REFUSED = [
    "http://api.example.com",
    "http://api.example.com:1996/",
    "http://10.0.0.5:1996",
    "http://192.168.1.10",
    "http://[2001:db8::1]:1996",
    "http://localhost.example.com",
    "ftp://api.example.com",
]
ALLOWED = [
    "https://api.example.com",
    "https://10.0.0.5:1996/",
    "http://localhost:1996",
    "http://LOCALHOST",
    "http://api.localhost:1996",
    "http://127.0.0.1:1996",
    "http://127.8.9.10",
    "http://[::1]:1996",
]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Every request the client would send, answered 200 without a network."""
    requests: List[Any] = []

    def record(
        self: httpx.Client, method: str, url: Any, **kwargs: Any
    ) -> httpx.Response:
        requests.append((method, str(self.base_url), dict(self.headers)))
        return httpx.Response(200, json={"team": {"id": "t1"}})

    monkeypatch.setattr(httpx.Client, "request", record)
    return requests


@pytest.mark.parametrize("url", REFUSED)
def test_the_root_key_is_not_sent_in_clear_text(url, sent):
    client = RemoteClient.connect(url, KEY)
    with pytest.raises(CLIError) as refused:
        client.call("GET", "/v1/team")
    assert refused.value.code == ExitCode.USAGE
    assert "https" in str(refused.value)
    assert sent == []


@pytest.mark.parametrize("url", ALLOWED)
def test_https_and_loopback_are_allowed(url, sent):
    client = RemoteClient.connect(url, KEY)
    assert client.call("GET", "/v1/team") == {"id": "t1"}
    assert len(sent) == 1
    assert sent[0][2]["x-api-key"] == KEY


def test_no_key_is_still_refused_first(sent):
    client = RemoteClient.connect("https://api.example.com", "")
    with pytest.raises(CLIError, match="root key"):
        client.call("GET", "/v1/team")
    assert sent == []


@pytest.mark.parametrize("url", REFUSED)
def test_key_travels_safely_refuses(url):
    from zephyrex.cli.Remote import key_travels_safely

    assert key_travels_safely(httpx.URL(url)) is False


@pytest.mark.parametrize("url", ALLOWED)
def test_key_travels_safely_allows(url):
    from zephyrex.cli.Remote import key_travels_safely

    assert key_travels_safely(httpx.URL(url)) is True

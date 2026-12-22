# SPDX-License-Identifier: AGPL-3.0-or-later
"""Card 253 / Zephyrex Client card 255: a one-time token in a link's query
string reaches access logs, proxies and the ``Referer``; a fragment stays in
the browser. ``token_link`` moves it to the fragment for client pages once
``LINK_TOKEN_IN_FRAGMENT`` is on, and never for the server's own routes."""

import pytest

from zephyrex.lib.LinkToken import LINK_TOKEN_IN_FRAGMENT, token_link

BASE = "https://app.example/user/magic"


@pytest.fixture
def fragment_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(LINK_TOKEN_IN_FRAGMENT, "true")


def test_the_query_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LINK_TOKEN_IN_FRAGMENT, raising=False)
    assert token_link(BASE, "abc") == f"{BASE}?token=abc"


@pytest.mark.parametrize("value", ["false", "0", "no", "off", ""])
def test_a_false_value_keeps_the_query(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv(LINK_TOKEN_IN_FRAGMENT, value)
    assert token_link(BASE, "abc") == f"{BASE}?token=abc"


@pytest.mark.usefixtures("fragment_on")
def test_switched_on_a_client_page_gets_the_fragment() -> None:
    link = token_link(BASE, "abc")
    assert link == f"{BASE}#token=abc"
    assert "?" not in link


@pytest.mark.usefixtures("fragment_on")
def test_a_server_route_keeps_the_query_when_switched_on() -> None:
    redeem = "https://api.example/v1/user/email/verify/redeem"
    assert token_link(redeem, "abc", to_server=True) == f"{redeem}?token=abc"


def test_a_base_with_a_query_gets_an_ampersand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(LINK_TOKEN_IN_FRAGMENT, raising=False)
    assert token_link(f"{BASE}?next=/x", "abc") == f"{BASE}?next=/x&token=abc"


@pytest.mark.parametrize("on", [False, True])
def test_the_token_is_escaped(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    monkeypatch.setenv(LINK_TOKEN_IN_FRAGMENT, "true" if on else "false")
    link = token_link(BASE, "a+b/c=&#d")
    assert link.endswith("token=a%2Bb%2Fc%3D%26%23d")

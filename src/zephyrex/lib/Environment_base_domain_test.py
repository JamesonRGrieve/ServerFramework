# SPDX-License-Identifier: AGPL-3.0-or-later
"""``extract_base_domain`` reads the public suffix list bundled with
tldextract and never the network: tldextract's default extractor fetched the
live list on first use, an unchecked, blocking outbound request made while
the root, system and template users were seeded (security audit,
2026-12-04)."""

from __future__ import annotations

import socket
from typing import Any, List

import pytest
import tldextract

from zephyrex.lib import Environment
from zephyrex.lib.Environment import extract_base_domain


@pytest.mark.parametrize(
    "uri, expected",
    [
        ("", ""),
        ("https://api.example.com/path?q=1", "example.com"),
        ("http://a.b.example.co.uk:8080/", "example.co.uk"),
        ("https://www.service.gov.in", "service.gov.in"),
        ("root@mail.example.org", "example.org"),
        ("http://localhost:1996", "localhost"),
        ("http://10.0.0.1:8080/x", "10.0.0.1"),
        ("http://[::1]:8080/", "[::1]"),
        ("http://[fe80::1]/", "[fe80::1]"),
        ("example", ""),
        ("http://intranet/", "intranet"),
    ],
)
def test_base_domains(uri, expected):
    assert extract_base_domain(uri) == expected


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Record (and refuse) every name lookup or connection attempted."""
    attempts: List[Any] = []

    def refuse(*args: Any, **kwargs: Any) -> Any:
        attempts.append(args)
        raise OSError("network refused by test")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


def test_no_network_on_first_use(monkeypatch, tmp_path, no_network):
    """A cold extractor (nothing cached) must still answer offline."""
    # A cold default extractor, as on a fresh host, for code that uses it.
    monkeypatch.setattr(
        tldextract.tldextract,
        "TLD_EXTRACTOR",
        tldextract.TLDExtract(cache_dir=str(tmp_path / "tld-cache")),
    )
    # The framework's own extractor, cold too.
    extractor = getattr(Environment, "_TLD_EXTRACT", None)
    if extractor is not None:
        monkeypatch.setattr(extractor, "_extractor", None, raising=False)

    assert extract_base_domain("https://shop.example.co.uk/") == "example.co.uk"
    assert no_network == []


def test_nothing_is_cached_under_home(monkeypatch, tmp_path, no_network):
    """The framework's extractor writes no cache file anywhere."""
    extractor = Environment._TLD_EXTRACT
    monkeypatch.setattr(extractor, "_extractor", None, raising=False)
    extract_base_domain("https://example.com")
    assert extractor._cache.enabled is False

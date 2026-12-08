# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for the H-2 SSRF guard in ``ProviderHTTPClient``.

The guard refuses outbound HTTP requests to internal/loopback/link-local
addresses (incl. cloud IMDS at 169.254.169.254) before any auth header,
rate token, or pool slot is spent. Operators expand the allowlist via
``EGRESS_ALLOWED_HOSTS``; setting ``DISABLE_SSRF_GUARD=1`` bypasses the
guard entirely (documented escape hatch for tests / proxy-fronted
deployments).
"""

from __future__ import annotations

from typing import Optional

import pytest


def _validator():
    from zephyrex.lib.ProviderHTTPClient import (
        SSRFGuardError,
        validate_outbound_url,
    )

    return SSRFGuardError, validate_outbound_url


def test_ssrf_blocks_loopback_literal():
    SSRFGuardError, validate = _validator()
    with pytest.raises(SSRFGuardError):
        validate("http://127.0.0.1/secret")


def test_ssrf_blocks_imds_literal():
    """The cloud-provider IMDS endpoint is the canonical SSRF target."""
    SSRFGuardError, validate = _validator()
    with pytest.raises(SSRFGuardError):
        validate("http://169.254.169.254/latest/meta-data/")


def test_ssrf_blocks_rfc1918():
    SSRFGuardError, validate = _validator()
    for url in (
        "http://10.1.2.3/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
    ):
        with pytest.raises(SSRFGuardError):
            validate(url)


def test_ssrf_blocks_ipv6_loopback():
    SSRFGuardError, validate = _validator()
    with pytest.raises(SSRFGuardError):
        validate("http://[::1]/secret")


def test_ssrf_blocks_unsupported_scheme():
    SSRFGuardError, validate = _validator()
    with pytest.raises(SSRFGuardError):
        validate("file:///etc/passwd")
    with pytest.raises(SSRFGuardError):
        validate("gopher://1.2.3.4/_smtp")


def test_ssrf_blocks_missing_host():
    SSRFGuardError, validate = _validator()
    with pytest.raises(SSRFGuardError):
        validate("http:///no-host")


def test_ssrf_allows_public_literal():
    _, validate = _validator()
    # 8.8.8.8 is public and not in any blocked range.
    validate("https://8.8.8.8/dns-query")


def test_ssrf_allowlist_via_env(monkeypatch):
    """``EGRESS_ALLOWED_HOSTS`` accepts a private host when a deployment
    legitimately needs to talk to a known internal service."""
    SSRFGuardError, validate = _validator()
    with pytest.raises(SSRFGuardError):
        validate("http://10.5.5.5/")

    monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", "10.5.5.5")
    validate("http://10.5.5.5/")


def test_ssrf_disabled_via_kill_switch(monkeypatch):
    _, validate = _validator()
    monkeypatch.setenv("DISABLE_SSRF_GUARD", "1")
    # Even literal loopback is allowed when the guard is disabled — the
    # documented escape hatch for tests and proxy-fronted deployments.
    validate("http://127.0.0.1/")


class TestAsyncValidation:
    """Async callers resolve hostnames off the event loop: a slow DNS answer
    holds only the request that asked, not the whole server."""

    @staticmethod
    def _slow_resolver(answer: str, delay: float = 0.3):
        import socket
        import time

        def getaddrinfo(host, port, *args, **kwargs):
            time.sleep(delay)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer, port))]

        return getaddrinfo

    def test_slow_lookup_does_not_stall_the_loop(self, monkeypatch):
        import asyncio
        import socket

        from zephyrex.lib.ProviderHTTPClient import validate_outbound_url_async

        monkeypatch.setattr(socket, "getaddrinfo", self._slow_resolver("93.184.216.34"))

        async def run() -> int:
            ticks = 0

            async def ticker() -> None:
                nonlocal ticks
                while True:
                    await asyncio.sleep(0.01)
                    ticks += 1

            task = asyncio.create_task(ticker())
            await validate_outbound_url_async("https://auth.example.test/.well-known/x")
            task.cancel()
            return ticks

        # A blocking lookup would leave the ticker at 0 for the whole 0.3 s.
        assert asyncio.run(run()) >= 5

    def test_async_refuses_a_host_resolving_to_a_blocked_address(self, monkeypatch):
        import asyncio
        import socket

        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url_async,
        )

        monkeypatch.setattr(socket, "getaddrinfo", self._slow_resolver("10.0.0.5", 0))
        with pytest.raises(SSRFGuardError):
            asyncio.run(validate_outbound_url_async("https://internal.example.test/"))

    def test_async_settles_literals_and_allowlist_without_a_lookup(self, monkeypatch):
        import asyncio
        import socket

        from zephyrex.lib.ProviderHTTPClient import (
            SSRFGuardError,
            validate_outbound_url_async,
        )

        def no_lookup(*args, **kwargs):
            raise AssertionError("no DNS lookup expected")

        monkeypatch.setattr(socket, "getaddrinfo", no_lookup)
        monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", "auth.example.test")
        asyncio.run(validate_outbound_url_async("https://auth.example.test/"))
        asyncio.run(validate_outbound_url_async("https://93.184.216.34/"))
        with pytest.raises(SSRFGuardError):
            asyncio.run(validate_outbound_url_async("http://127.0.0.1/"))


@pytest.mark.parametrize(
    "allowed, host, port, listed",
    [
        ("idp.internal", "idp.internal", None, True),
        ("IdP.Internal", "idp.internal", 8080, True),
        ("idp.internal:8080", "idp.internal", 8080, True),
        ("idp.internal:8080", "idp.internal", 9090, False),
        ("idp.internal:8080", "idp.internal", None, False),
        ("other.internal", "idp.internal", None, False),
        ("", "idp.internal", None, False),
        ("idp.internal", None, None, False),
    ],
)
def test_the_egress_allow_list_is_read_one_way(
    monkeypatch: pytest.MonkeyPatch,
    allowed: str,
    host: Optional[str],
    port: Optional[int],
    listed: bool,
) -> None:
    """Every caller deciding by EGRESS_ALLOWED_HOSTS (the SSRF guard, the
    SAML consumer's plain-HTTP metadata fetch) reads it through one
    function: a host, or host:port, case-insensitively."""
    from zephyrex.lib.ProviderHTTPClient import is_egress_allow_listed

    monkeypatch.setenv("EGRESS_ALLOWED_HOSTS", allowed)
    assert is_egress_allow_listed(host, port) is listed

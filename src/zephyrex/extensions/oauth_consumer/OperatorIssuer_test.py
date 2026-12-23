# SPDX-License-Identifier: AGPL-3.0-or-later
"""The operator's OIDC issuer passes the SSRF guard on a private address;
a user's or team's issuer does not. auth.zephyrex.ca resolves to 192.168.7.1
on the app guests, and every sign-in failed to start until each app named
it in EGRESS_ALLOWED_HOSTS (Practice Interview, Chronos, 2026-12-03)."""

from __future__ import annotations

import contextvars
import socket
from types import SimpleNamespace

import pytest

from zephyrex.extensions.oauth_consumer.PRV_OIDC import PRV_OIDC
from zephyrex.lib.ProviderHTTPClient import (
    SSRFGuardError,
    trusted_hosts,
    validate_outbound_url,
)


@pytest.fixture(autouse=True)
def _private_issuer(monkeypatch):
    monkeypatch.delenv("DISABLE_SSRF_GUARD", raising=False)
    monkeypatch.delenv("EGRESS_ALLOWED_HOSTS", raising=False)

    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.7.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def _instance(scope: str) -> SimpleNamespace:
    settings = {"issuer": "https://auth.example.test/application/o/app/"}
    return SimpleNamespace(scope=scope, get_setting=settings.get, issuer=None)


def test_the_guard_refuses_a_private_issuer_and_names_the_way_out():
    with pytest.raises(SSRFGuardError, match="EGRESS_ALLOWED_HOSTS"):
        validate_outbound_url("https://auth.example.test/.well-known/x")


def test_a_trusted_host_passes_within_its_block_only():
    with trusted_hosts("auth.example.test"):
        validate_outbound_url("https://auth.example.test/.well-known/x")
        with pytest.raises(SSRFGuardError):
            validate_outbound_url("https://other.example.test/")
    with pytest.raises(SSRFGuardError):
        validate_outbound_url("https://auth.example.test/.well-known/x")


def test_a_trust_closed_in_another_context_is_not_an_error():
    """A stream's generator holding the trust may be closed by a finalizer
    in a context that never held it (an AI gateway's chat stream)."""
    opened = contextvars.copy_context()
    scope = trusted_hosts("auth.example.test")
    opened.run(scope.__enter__)
    opened.copy().run(scope.__exit__, None, None, None)
    with pytest.raises(SSRFGuardError):
        validate_outbound_url("https://auth.example.test/.well-known/x")


@pytest.mark.parametrize("scope", ["root", "system"])
def test_an_operator_instance_trusts_its_issuer(scope):
    assert PRV_OIDC.operator_hosts(_instance(scope)) == ("auth.example.test",)


@pytest.mark.parametrize("scope", ["user", "team"])
def test_a_user_or_team_instance_trusts_nothing(scope):
    assert PRV_OIDC.operator_hosts(_instance(scope)) == ()

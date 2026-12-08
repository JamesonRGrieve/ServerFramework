# SPDX-License-Identifier: AGPL-3.0-or-later
"""The base provider's one-probe health check, ``http_health``, and what a
probe's HTTP status says about an upstream (``health_from_status``). A
refused credential or a failure to serve is DOWN; a reachable upstream
answering abnormally is DEGRADED."""

from typing import Any, ClassVar, Optional

import httpx
import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticProvider,
    HealthStatus,
    InstanceSetting,
    health_from_status,
)

URL = "https://api.example.com/v1/status"


class ProbedProvider(AbstractStaticProvider):
    name: ClassVar[str] = "probed_stub"


class SelfSignedProvider(ProbedProvider):
    """A self-hosted upstream: certificate checks follow its setting."""

    name: ClassVar[str] = "self_signed_stub"
    tls_verify_setting: ClassVar[Optional[str]] = "tls_verify"
    instance_settings = (
        InstanceSetting(
            "tls_verify",
            "Verify the certificate",
            env="SELF_SIGNED_STUB_TLS_VERIFY",
            default="true",
        ),
    )


@pytest.mark.parametrize(
    "status,expected,detail",
    [
        (200, HealthStatus.OK, "probe status 200"),
        (301, HealthStatus.DEGRADED, "probe status 301"),
        (401, HealthStatus.DOWN, "credentials refused"),
        (403, HealthStatus.DOWN, "credentials refused"),
        (404, HealthStatus.DEGRADED, "probe status 404"),
        (429, HealthStatus.DEGRADED, "probe status 429"),
        (500, HealthStatus.DOWN, "probe status 500"),
        (503, HealthStatus.DOWN, "probe status 503"),
    ],
)
def test_a_probe_status_reads_as(stand_in, status, expected, detail):
    stand_in.on("api.example.com", httpx.Response(status))
    report = ProbedProvider.http_health("GET", URL, label="probe")
    assert (report.status, report.detail) == (expected, detail)
    (request,) = stand_in.to("api.example.com")
    assert (request.method, str(request.url)) == ("GET", URL)


def test_a_rate_limit_names_its_retry_after(stand_in):
    stand_in.on("api.example.com", httpx.Response(429, headers={"Retry-After": "30"}))
    report = ProbedProvider.http_health("GET", URL, label="probe")
    assert report.status is HealthStatus.DEGRADED
    assert report.detail == "probe status 429, retry after 30"


def test_an_unreachable_upstream_is_down_naming_only_the_error_type(stand_in):
    def refuse(request: httpx.Request) -> Any:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    stand_in.on("api.example.com", refuse)
    report = ProbedProvider.http_health(
        "POST", URL, label="probe", json={"api_key": "sk-secret"}
    )
    assert report.status is HealthStatus.DOWN
    assert report.detail == "network error: ConnectError"


def test_the_probe_sends_what_it_is_given(stand_in):
    stand_in.on("api.example.com", httpx.Response(200))
    ProbedProvider.http_health(
        "GET",
        URL,
        label="probe",
        headers={"Authorization": "Bearer t"},
        params={"event": "delivered"},
    )
    (request,) = stand_in.seen
    assert request.headers["authorization"] == "Bearer t"
    assert request.url.params["event"] == "delivered"


def test_health_from_status_without_a_retry_after():
    assert health_from_status(429, "probe").detail == "probe status 429"


class TestTlsVerify:
    def test_a_provider_without_the_setting_always_verifies(self, set_env):
        assert ProbedProvider.http_policy(None).tls_verify is True

    def test_the_named_setting_turns_verification_off(self, set_env):
        assert SelfSignedProvider.http_policy(None).tls_verify is True
        set_env("SELF_SIGNED_STUB_TLS_VERIFY", "false")
        assert SelfSignedProvider.http_policy(None).tls_verify is False

    def test_the_client_carries_the_policy(self, set_env):
        set_env("SELF_SIGNED_STUB_TLS_VERIFY", "false")
        client = SelfSignedProvider.http(None)
        assert client.policy.tls_verify is False
        assert client.policy.timeout == SelfSignedProvider.http_timeout_seconds

    def test_a_health_probe_uses_the_short_timeout(self):
        assert SelfSignedProvider.http_policy(None, timeout=5.0).timeout == 5.0

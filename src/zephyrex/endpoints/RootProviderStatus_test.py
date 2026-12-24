# SPDX-License-Identifier: AGPL-3.0-or-later
"""GET /v1/provider/root/status: environment configuration of every loaded
provider, root only, with secret values never returned."""

import os
from typing import Any, Callable, Dict, List, Tuple, cast

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.AbstractExtensionProvider import HealthReport, HealthStatus
from zephyrex.extensions.email.EXT_EMail import EXT_EMail
from zephyrex.extensions.email.PRV_IMAP_EMail import IMAPProvider
from zephyrex.extensions.math.PRV_WolframAlpha import PRV_WolframAlpha_Math
from zephyrex.extensions.messaging.PRV_Microsoft import PRV_Microsoft_Messaging
from zephyrex.extensions.secret_vault.EXT_Secret_Vault import EXT_Secret_Vault
from zephyrex.logic.BLL_Providers import root_provider_status
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)

STATUS = "/v1/provider/root/status"


def _root() -> Dict[str, str]:
    return {"X-API-Key": os.environ["ROOT_API_KEY"]}


def _providers(server: Any) -> List[Dict[str, Any]]:
    response = server.get(STATUS, headers=_root())
    assert response.status_code == 200, response.text
    providers: List[Dict[str, Any]] = response.json()["providers"]
    return providers


def _setting(server: Any, secret: bool) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    return next(
        (p, s)
        for p in _providers(server)
        for s in p["settings"]
        if s["secret"] is secret
    )


def _reported(server: Any, provider: str, key: str) -> Dict[str, Any]:
    found = next(
        s
        for p in _providers(server)
        if p["provider"] == provider
        for s in p["settings"]
        if s["key"] == key
    )
    return cast(Dict[str, Any], found)


def _email_providers(server: Any) -> List[Any]:
    """The provider classes the email extension loaded into this app."""
    registry = server.app.state.model_registry.extension_registry
    return list(registry.extension_providers["email"])


def _stub_health(
    monkeypatch: Any, providers: List[Any], check: Callable[[Any], HealthReport]
) -> List[str]:
    """Every one of ``providers`` answers its health from ``check``, never
    its real (upstream-calling) check; the providers asked, in order."""
    asked: List[str] = []

    def stubbed(cls: Any) -> HealthReport:
        asked.append(cls.name)
        return check(cls)

    for provider_cls in providers:
        monkeypatch.setattr(provider_cls, "health_check", classmethod(stubbed))
        monkeypatch.setattr(provider_cls, "_cached_health", None)
    return asked


# Query probes (zephyrex.testing.QueryProbes).
def _probe_status(context: ProbeContext) -> Any:
    return context.server.get(STATUS, headers=context.headers)


QUERY_PROBES = {"ProviderManager.root_status_route": _probe_status}


class TestRootProviderStatus(ExtensionServerMixin):
    """Against an app that loads the email extension and its providers."""

    extension_class = EXT_EMail

    def test_non_root_is_refused(self, server, admin_a):
        response = server.get(
            STATUS, headers={"Authorization": f"Bearer {admin_a.jwt}"}
        )
        assert response.status_code == 403, response.text

    def test_query_probes_flat_with_unrelated_data(self, server):
        """The status reads the environment, not rows: root's sign-in reads
        its own, however many other accounts there are."""
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        metadata = registry.database_manager.Base.metadata
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server, user=None, team=None, entity=None, headers=_root()
            ),
            registry.database_manager.engine,
            [table for table in metadata.sorted_tables if table.name == "users"],
        )

    def test_lists_loaded_providers_with_their_settings(self, server):
        providers = _providers(server)
        assert {p["extension"] for p in providers} >= {"email"}
        for provider in providers:
            assert set(provider) == {
                "provider",
                "extension",
                "configured",
                "settings",
                "health",
            }
            assert provider["health"] is None
            for setting in provider["settings"]:
                assert set(setting) == {"key", "secret", "set", "value", "optional"}

    def test_secret_values_are_reported_only_as_set(self, server, monkeypatch):
        provider, setting = _setting(server, secret=True)
        secret_value = "zx-status-probe-secret-value"
        monkeypatch.setenv(setting["key"], secret_value)

        response = server.get(STATUS, headers=_root())
        assert response.status_code == 200, response.text
        assert secret_value not in response.text

        reported = _reported(server, provider["provider"], setting["key"])
        assert reported["set"] is True
        assert reported["value"] is None

    def test_extension_narrows_the_list(self, server):
        response = server.get(STATUS, params={"extension": "email"}, headers=_root())
        providers = response.json()["providers"]
        assert providers
        assert {p["extension"] for p in providers} == {"email"}

        none = server.get(STATUS, params={"extension": "nonesuch"}, headers=_root())
        assert none.json() == {"providers": []}

    def test_health_is_checked_only_when_asked(self, server, monkeypatch):
        providers = _email_providers(server)
        target = providers[0]

        def check(cls: Any) -> HealthReport:
            if cls is target:
                return HealthReport(HealthStatus.DEGRADED, detail="probe")
            return HealthReport(HealthStatus.OK, detail="stub")

        asked = _stub_health(monkeypatch, providers, check)

        server.get(STATUS, params={"extension": "email"}, headers=_root())
        assert asked == []

        checked = server.get(
            STATUS, params={"extension": "email", "health": "true"}, headers=_root()
        )
        reported = next(
            p for p in checked.json()["providers"] if p["provider"] == target.name
        )
        assert reported["health"] == {"status": "degraded", "detail": "probe"}
        # Every provider's check was the stub: none reached its upstream.
        assert sorted(asked) == sorted(p.name for p in providers)

    def test_a_health_check_that_raises_reports_down(self, server, monkeypatch):
        providers = _email_providers(server)
        target = providers[0]

        def check(cls: Any) -> HealthReport:
            if cls is target:
                raise RuntimeError("upstream exploded with a secret-ish message")
            return HealthReport(HealthStatus.OK, detail="stub")

        asked = _stub_health(monkeypatch, providers, check)

        response = server.get(
            STATUS, params={"extension": "email", "health": "true"}, headers=_root()
        )
        assert "secret-ish" not in response.text
        reported = next(
            p for p in response.json()["providers"] if p["provider"] == target.name
        )
        assert reported["health"] == {
            "status": "down",
            "detail": "health check failed: RuntimeError",
        }
        assert sorted(asked) == sorted(p.name for p in providers)

    def test_a_provider_without_credentials_is_not_configured_and_calls_nobody(
        self, server, monkeypatch
    ):
        """No instance and no credentials: nothing to check, so no provider
        calls its upstream (an IMAP provider's declared default host, such
        as Yahoo's, is no account), and each says so."""
        providers = _email_providers(server)
        for provider_cls in providers:
            for declared in provider_cls.instance_settings:
                if declared.env:
                    monkeypatch.delenv(declared.env, raising=False)
            for key in getattr(provider_cls, "_env", None) or {}:
                monkeypatch.delenv(key, raising=False)
            monkeypatch.setattr(provider_cls, "_cached_health", None)

        response = server.get(
            STATUS, params={"extension": "email", "health": "true"}, headers=_root()
        )
        assert response.status_code == 200, response.text
        health = {p["provider"]: p["health"] for p in response.json()["providers"]}
        mailboxes = [p.name for p in providers if issubclass(p, IMAPProvider)]
        assert mailboxes, "the app loaded no IMAP-family provider"
        for name in mailboxes:
            assert health[name]["status"] == "not_configured", (name, health[name])
        for name, reported in health.items():
            assert reported["status"] in ("not_configured", "ok"), (name, reported)

    def test_plain_values_are_returned(self, server, monkeypatch):
        # A required plain setting, named by what it is: within an extension the
        # providers come in discovery (directory) order, so "the first plain
        # setting" can be an optional one on another checkout.
        provider, setting = next(
            (p, s)
            for p in _providers(server)
            for s in p["settings"]
            if s["secret"] is False and s["optional"] is False
        )
        monkeypatch.setenv(setting["key"], "plain-visible-value")

        assert _reported(server, provider["provider"], setting["key"]) == {
            "key": setting["key"],
            "secret": False,
            "set": True,
            "value": "plain-visible-value",
            "optional": False,
        }


class TestSecretVaultStatus(ExtensionServerMixin):
    """The secret-vault admin page reads ?extension=secret_vault&health=true."""

    extension_class = EXT_Secret_Vault

    def test_openbao_reports_its_settings_and_health(self, server, monkeypatch):
        monkeypatch.setenv("OPENBAO_ADDR", "https://bao.example.invalid:8200")
        monkeypatch.setenv("OPENBAO_TOKEN", "zx-probe-vault-token")
        monkeypatch.setenv("OPENBAO_MOUNT_POINT", "kv")
        registry = server.app.state.model_registry.extension_registry
        (openbao,) = registry.extension_providers["secret_vault"]
        monkeypatch.setattr(openbao, "_cached_health", None)

        response = server.get(
            STATUS,
            params={"extension": "secret_vault", "health": "true"},
            headers=_root(),
        )
        assert response.status_code == 200, response.text
        assert "zx-probe-vault-token" not in response.text
        (provider,) = response.json()["providers"]
        assert provider["provider"] == "openbao"
        settings = {s["key"]: s for s in provider["settings"]}
        assert settings["OPENBAO_ADDR"]["value"] == "https://bao.example.invalid:8200"
        assert settings["OPENBAO_MOUNT_POINT"]["value"] == "kv"
        assert settings["OPENBAO_TOKEN"] == {
            "key": "OPENBAO_TOKEN",
            "secret": True,
            "set": True,
            "value": None,
            "optional": False,
        }
        # The address does not resolve: a live check, reported, not raised.
        assert provider["health"]["status"] in ("down", "degraded")


@pytest.mark.parametrize(
    "provider_cls, variable, value",
    [
        (
            PRV_Microsoft_Messaging,
            "TEAMS_WEBHOOK_URL",
            "https://example.invalid/workflows/zx-probe-teams-hook",
        ),
        (PRV_WolframAlpha_Math, "WOLFRAM_ALPHA_APPID", "ZX-PROBE-APPID"),
    ],
)
def test_a_declared_secret_is_reported_only_as_set_whatever_its_name(
    monkeypatch, provider_cls, variable, value
):
    """The provider declares the setting secret; its variable's name looks
    harmless to the name check (no KEY, TOKEN, SECRET…). Its value must
    still never be returned."""
    monkeypatch.setenv(variable, value)

    response = root_provider_status({"probe": [provider_cls]})
    assert value not in response.model_dump_json()
    (provider,) = response.providers
    (reported,) = [s for s in provider.settings if s.key == variable]
    assert reported.secret is True
    assert reported.set is True
    assert reported.value is None

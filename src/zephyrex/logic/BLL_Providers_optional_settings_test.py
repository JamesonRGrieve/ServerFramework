# SPDX-License-Identifier: AGPL-3.0-or-later
"""A setting declared ``optional`` is one the provider works without: it
has no default, and it never makes the provider unconfigured (2026-12-08).

``configured`` means every declared variable with no default that is not
optional is set, and at least one declared variable is set. Before the
flag, an AWS S3 account (no endpoint), a relay-only Proxmox Mail Gateway
(no SMTP AUTH, no REST API) or a Stripe account without webhooks read as
not configured."""

import ast
import re
import sys
from typing import Any, Dict, List, Set, Tuple

import pytest

from zephyrex.lib import Environment
from zephyrex.logic.BLL_Providers_declared_settings_test import (
    PROVIDERS,
    _by_name,
    _listed,
)

# Words a description uses for a setting the provider works without.
OPTIONAL_WORDING = re.compile(
    r"\bempty\b|\bwhen (set|the|a|it)\b|\(default:|\bonly for\b", re.I
)


def _declared(provider_cls: Any) -> List[Any]:
    return [
        declared
        for declared in getattr(provider_cls, "instance_settings", ()) or ()
        if declared.env
    ]


def _required_envs(provider_cls: Any) -> Set[str]:
    """The variables the provider's configuration needs: each it reads
    (``_env``, its settings' and its own) with no default, unless a setting
    declares it optional."""
    return {
        name
        for name, default in provider_cls._env.items()
        if default in ("", None) and name not in _optional_envs(provider_cls)
    }


def _optional_envs(provider_cls: Any) -> Set[str]:
    return {declared.env for declared in _declared(provider_cls) if declared.optional}


def _set(monkeypatch, name: str, value: str) -> None:
    """Set ``name`` as the deployment would: a core setting (the database's
    ``DATABASE_*``) is read from ``settings``, not the process environment."""
    monkeypatch.setenv(name, value)
    if hasattr(Environment.settings, name):
        monkeypatch.setattr(Environment.settings, name, value)


def _unset(monkeypatch, name: str) -> None:
    monkeypatch.delenv(name, raising=False)
    if hasattr(Environment.settings, name):
        monkeypatch.setattr(Environment.settings, name, "")


def _unset_all(monkeypatch, provider_cls: Any) -> None:
    for name in dict.keys(provider_cls._env):
        _unset(monkeypatch, name)


PROVIDERS_WITH_REQUIRED = [cls for cls in PROVIDERS if _required_envs(cls)]


def test_the_sweep_reaches_providers_with_optional_settings():
    names = {cls.name for cls in PROVIDERS if _optional_envs(cls)}
    assert {"s3", "proxmox_mail_gateway", "stripe", "kerberos_keytab"} <= names


@pytest.mark.parametrize("provider_cls", PROVIDERS, ids=lambda cls: cls.name)
def test_a_setting_described_as_optional_is_declared_optional(provider_cls):
    """Backstop lint: a no-default setting whose description says it may be
    empty, applies only when set, or has a computed default is optional."""
    misdeclared = {
        declared.env
        for declared in _declared(provider_cls)
        if declared.default in ("", None)
        and not declared.optional
        and OPTIONAL_WORDING.search(declared.description)
    }
    assert misdeclared == set()


# The base provider's generic helpers (``token`` reads ``api_key``) serve a
# provider that calls them; one whose key is optional reads it its own way.
_GENERIC = "zephyrex.extensions.AbstractExtensionProvider"


def _required_reads(provider_cls: Any) -> List[Tuple[str, str]]:
    """Every ``required(<instance>, "<key>")`` in the provider's class
    hierarchy's own modules (not the base's generic helpers), with the
    function it is in: ``required`` raises when the setting is unset."""
    found: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for klass in provider_cls.__mro__:
        module = sys.modules.get(klass.__module__)
        path = getattr(module, "__file__", None)
        if (
            not path
            or path in seen
            or not klass.__module__.startswith("zephyrex.")
            or klass.__module__ == _GENERIC
        ):
            continue
        seen.add(path)
        tree = ast.parse(open(path).read())
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(function):
                if (
                    isinstance(call, ast.Call)
                    and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "required"
                    and len(call.args) == 2
                    and isinstance(call.args[1], ast.Constant)
                ):
                    found.append((str(call.args[1].value), function.name))
    return found


@pytest.mark.parametrize(
    "provider_cls",
    [cls for cls in PROVIDERS if _optional_envs(cls)],
    ids=lambda cls: cls.name,
)
def test_an_optional_setting_is_required_only_by_webhook_verification(provider_cls):
    """The reverse check: an optional setting has a path that runs when it is
    unset. ``required`` refuses an unset one, so nothing calls it on an
    optional key outside the one place that alone needs it: verifying a
    webhook (only webhooks need its secret), or an ability whose model is
    its own setting (a gateway's transcription model: chat runs without
    it, and an instance without it is unconfigured for transcription
    only)."""
    optional_keys = {
        declared.key for declared in _declared(provider_cls) if declared.optional
    }
    refusing = {
        (key, function)
        for key, function in _required_reads(provider_cls)
        if key in optional_keys and not _needs_it_alone(key, function)
    }
    assert refusing == set()


# Optional keys that only one ability needs, by the methods of that ability.
_ABILITY_ONLY_KEYS = {
    "transcription_model": {"transcribe", "transcribe_timed"},
}


def _needs_it_alone(key: str, function: str) -> bool:
    if function == "verify_webhook":
        return True
    return function in _ABILITY_ONLY_KEYS.get(key, set())


@pytest.mark.parametrize(
    "provider_cls", PROVIDERS_WITH_REQUIRED, ids=lambda cls: cls.name
)
def test_required_settings_alone_configure_a_provider(provider_cls, monkeypatch):
    _unset_all(monkeypatch, provider_cls)
    for name in _required_envs(provider_cls):
        _set(monkeypatch, name, "set-by-the-deployment")
    assert provider_cls.is_configured() is True
    for name in _required_envs(provider_cls):
        _unset(monkeypatch, name)
        assert provider_cls.is_configured() is False, name
        _set(monkeypatch, name, "set-by-the-deployment")


def test_the_root_status_shows_the_flag(monkeypatch):
    listed = _listed(_by_name("s3"))
    assert listed["S3_ENDPOINT_URL"].optional is True
    assert listed["S3_BUCKET"].optional is False


CASES: Dict[str, Tuple[Dict[str, str], Set[str]]] = {
    # AWS: no endpoint.
    "s3": (
        {
            "S3_ACCESS_KEY_ID": "AKIA",
            "S3_SECRET_ACCESS_KEY": "secret",
            "S3_BUCKET": "b",
        },
        {"S3_ENDPOINT_URL"},
    ),
    # A relay without SMTP AUTH, and no REST API.
    "proxmox_mail_gateway": (
        {"PMG_SMTP_HOST": "relay.lan", "PMG_FROM_EMAIL": "a@b.c"},
        {"PMG_SMTP_USERNAME", "PMG_API_URL", "PMG_API_TOKEN", "PMG_WEBHOOK_SECRET"},
    ),
    "stripe": ({"STRIPE_API_KEY": "sk_live"}, {"STRIPE_WEBHOOK_SECRET"}),
    "kerberos_keytab": (
        {"KERBEROS_CONSUMER_KEYTAB": "a2V5dGFi"},
        {"KERBEROS_CONSUMER_ALLOWED_REALMS"},
    ),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_working_deployment_reads_configured(name, monkeypatch):
    provider_cls = _by_name(name)
    variables, left_unset = CASES[name]
    assert left_unset <= _optional_envs(provider_cls)
    _unset_all(monkeypatch, provider_cls)
    for variable, value in variables.items():
        assert variable in provider_cls._env, variable
        _set(monkeypatch, variable, value)
    assert provider_cls.is_configured() is True
    status = {setting.key: setting for setting in _listed(provider_cls).values()}
    assert all(status[variable].optional for variable in left_unset)

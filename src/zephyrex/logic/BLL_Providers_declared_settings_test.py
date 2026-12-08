# SPDX-License-Identifier: AGPL-3.0-or-later
"""The root status lists each provider's declared settings, and only those
(2026-12-08).

A provider's environment variables are the ones its ``instance_settings``
read, plus any its ``_env`` names itself. Nothing is added for it by
extension type: the six names once registered for every external provider
(``<NAME>_API_KEY``, ``_SECRET_KEY``, ``_WEBHOOK_SECRET``, ``_CURRENCY``,
``_TIMEOUT``, ``_RETRY_COUNT``) and the two for a database one
(``_DB_CONNECTION``, ``_MIGRATION_ENABLED``) were read by nothing, and the
root status listed them as settings. ``configured`` means the deployment
set every required variable (one with no default) and at least one."""

import importlib
import inspect
import sys
from pathlib import Path
from typing import Any, Dict, List, Set, cast

import pytest

import zephyrex.extensions as extensions_package
from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticProvider,
    HealthStatus,
)
from zephyrex.logic.BLL_Providers import root_provider_status

PHANTOM_SUFFIXES = (
    "_API_KEY",
    "_SECRET_KEY",
    "_WEBHOOK_SECRET",
    "_CURRENCY",
    "_TIMEOUT",
    "_RETRY_COUNT",
    "_DB_CONNECTION",
    "_MIGRATION_ENABLED",
)


def _subclasses(cls: type) -> Set[type]:
    found: Set[type] = set()
    for sub in cast(List[type], type.__subclasses__(cls)):
        found.add(sub)
        found |= _subclasses(sub)
    return found


def _providers() -> List[Any]:
    """Every concrete provider class in the framework's PRV_ modules."""
    root = Path(next(iter(extensions_package.__path__)))
    for module_file in sorted(root.glob("*/PRV_*.py")):
        if module_file.stem.endswith("_test"):
            continue
        dotted = f"zephyrex.extensions.{module_file.parent.name}.{module_file.stem}"
        try:
            importlib.import_module(dotted)
        except ImportError:
            # An optional SDK this environment lacks: its provider is not
            # loadable here, and the named-provider assertion below catches a
            # sweep that reaches too few.
            continue
    return sorted(
        (
            cls
            for cls in _subclasses(AbstractStaticProvider)
            if ".PRV_" in cls.__module__
            and not cls.__module__.endswith("_test")
            and bool(getattr(cls, "name", ""))
        ),
        key=lambda cls: (cls.__module__, cls.__name__),
    )


PROVIDERS = _providers()


def _by_name(name: str) -> Any:
    (found,) = [cls for cls in PROVIDERS if cls.name == name]
    return found


def _listed(provider_cls: Any) -> Dict[str, Any]:
    status = root_provider_status({"probe": [provider_cls]})
    (entry,) = status.providers
    return {setting.key: setting for setting in entry.settings}


def _declared_envs(provider_cls: Any) -> Set[str]:
    return {
        declared.env
        for declared in getattr(provider_cls, "instance_settings", ()) or ()
        if declared.env
    }


def _sources(provider_cls: Any) -> str:
    """The source of every module the provider's class hierarchy is defined
    in: where an ``_env`` it names itself is written."""
    texts = []
    for klass in provider_cls.__mro__:
        module = sys.modules.get(klass.__module__)
        if module is not None and klass.__module__.startswith("zephyrex."):
            try:
                texts.append(inspect.getsource(module))
            except (OSError, TypeError):
                continue
    return "\n".join(texts)


def test_the_sweep_reaches_the_named_providers():
    names = {cls.name for cls in PROVIDERS}
    assert {
        "stripe",
        "twilio",
        "tesla",
        "discord",
        "forward_auth_verifier",
        "kerberos_keytab",
        "saml_idp_signing_key",
        "x509_certificate_authority",
    } <= names
    assert len(PROVIDERS) > 100


@pytest.mark.parametrize("provider_cls", PROVIDERS, ids=lambda cls: cls.name)
def test_the_root_status_lists_only_declared_settings(provider_cls):
    """Every setting a provider declares is listed, and every listed name is
    one it declares: a setting's env name, or a name its own source writes
    (an ``_env`` entry)."""
    listed = set(_listed(provider_cls))
    declared = _declared_envs(provider_cls)
    assert declared <= listed
    source = _sources(provider_cls)
    undeclared = {
        name
        for name in listed - declared
        if f'"{name}"' not in source and f"'{name}'" not in source
    }
    assert undeclared == set(), f"{provider_cls.name} lists undeclared {undeclared}"


@pytest.mark.parametrize("provider_cls", PROVIDERS, ids=lambda cls: cls.name)
def test_no_name_is_added_by_extension_type(provider_cls):
    prefix = provider_cls.name.upper()
    phantoms = {prefix + suffix for suffix in PHANTOM_SUFFIXES}
    source = _sources(provider_cls)
    added = {
        name
        for name in phantoms & set(_listed(provider_cls))
        if name not in _declared_envs(provider_cls) and f'"{name}"' not in source
    }
    assert added == set()


def test_stripe_without_a_key_is_not_configured(monkeypatch):
    stripe = _by_name("stripe")
    listed = _listed(stripe)
    assert {"STRIPE_API_KEY", "STRIPE_WEBHOOK_SECRET"} <= set(listed)
    assert "STRIPE_CURRENCY" not in listed
    for name in _declared_envs(stripe):
        monkeypatch.delenv(name, raising=False)
    status = root_provider_status({"payment": [stripe]})
    (entry,) = status.providers
    assert entry.configured is False
    assert stripe.is_configured() is False
    assert stripe.health_check().status is HealthStatus.NOT_CONFIGURED


def test_an_unset_optional_setting_never_unconfigures_a_provider(monkeypatch):
    """Tesla's API address has a default: a deployment that set only the
    token is configured."""
    tesla = _by_name("tesla")
    assert {"TESLA_ACCESS_TOKEN", "TESLA_API_URL"} <= set(_listed(tesla))
    monkeypatch.delenv("TESLA_API_URL", raising=False)
    monkeypatch.delenv("TESLA_ACCESS_TOKEN", raising=False)
    assert tesla.is_configured() is False
    monkeypatch.setenv("TESLA_ACCESS_TOKEN", "operator-token")
    assert tesla.is_configured() is True


@pytest.mark.parametrize(
    "name",
    [
        "forward_auth_verifier",
        "kerberos_keytab",
        "saml_idp_signing_key",
        "x509_certificate_authority",
    ],
)
def test_an_auth_provider_lists_exactly_what_it_reads(name):
    """These declare no _env of their own: their list is their settings'
    env names, nothing more and nothing less."""
    provider_cls = _by_name(name)
    assert _declared_envs(provider_cls)
    assert set(_listed(provider_cls)) == _declared_envs(provider_cls)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether the deployment configured a value is not whether env() answers
(2026-12-05).

Since declared ``_env`` defaults answer ``env()`` (B1 gate 2), a reader that
took any answer as configuration counted every provider as configured: the
root rotation seeded unconfigured providers (SF Providers, 73fea06c), the
root status report marked defaults as set, and ``is_configured`` called a
provider ready on its defaults alone. ``env_is_set`` answers only for a
settings field or a non-empty process environment variable."""

from __future__ import annotations

import uuid
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticProvider
from zephyrex.lib.Environment import env, env_is_set, register_extension_env_vars
from zephyrex.logic.BLL_Providers import root_provider_status


def _name(stem: str) -> str:
    return f"ZX_TEST_{stem}_{uuid.uuid4().hex[:8].upper()}"


def _fake_provider(env_vars: Dict[str, Any]) -> type:
    register_extension_env_vars(env_vars)
    return type(
        "FakeProvider",
        (),
        {
            "_env": env_vars,
            "name": "fake",
            "is_configured": AbstractStaticProvider.__dict__["is_configured"],
        },
    )


def test_a_declared_default_is_not_a_configured_value(monkeypatch):
    name = _name("DECLARED")
    register_extension_env_vars({name: "a-default"})
    monkeypatch.delenv(name, raising=False)
    assert env(name) == "a-default"
    assert env_is_set(name) is False


def test_a_process_value_is_configured(monkeypatch):
    name = _name("PROCESS")
    register_extension_env_vars({name: "a-default"})
    monkeypatch.setenv(name, "operator")
    assert env_is_set(name) is True


@pytest.mark.parametrize("blank", ["", "   "])
def test_a_blank_process_value_is_not_configured(monkeypatch, blank):
    name = _name("BLANK")
    monkeypatch.setenv(name, blank)
    assert env_is_set(name) is False


def test_an_unknown_unset_name_is_not_configured():
    assert env_is_set(_name("UNKNOWN")) is False


def test_a_settings_field_with_a_value_is_configured():
    assert env("DATABASE_TYPE")
    assert env_is_set("DATABASE_TYPE") is True


def test_a_provider_on_defaults_alone_is_not_configured(monkeypatch):
    url, timeout = _name("URL"), _name("TIMEOUT")
    provider = _fake_provider({url: "https://example.invalid", timeout: "30"})
    monkeypatch.delenv(url, raising=False)
    monkeypatch.delenv(timeout, raising=False)
    assert provider.is_configured() is False
    monkeypatch.setenv(url, "https://configured.invalid")
    assert provider.is_configured() is True, "the timeout has a default"
    monkeypatch.setenv(timeout, "10")
    assert provider.is_configured() is True


def test_an_unset_optional_variable_does_not_unconfigure_a_provider(monkeypatch):
    """A required key set plus an unset optional variable with a default."""
    key, timeout = _name("KEY"), _name("TIMEOUT")
    provider = _fake_provider({key: "", timeout: "30"})
    monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(timeout, raising=False)
    assert provider.is_configured() is False, "its key's default is no key"
    monkeypatch.setenv(key, "operator-key")
    assert provider.is_configured() is True


def test_a_provider_with_no_variables_is_configured():
    assert _fake_provider({}).is_configured() is True


def test_the_root_status_reports_defaults_as_unset(monkeypatch):
    key, other = _name("KEY"), _name("HOST")
    provider = _fake_provider({key: "", other: "localhost"})
    monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(other, raising=False)
    status = root_provider_status({"fake_ext": [provider]})
    (entry,) = status.providers
    by_key = {s.key: s for s in entry.settings}
    assert by_key[other].set is False
    assert by_key[other].value == "localhost", "the effective value is still shown"
    assert by_key[key].set is False
    assert entry.configured is False

    monkeypatch.setenv(other, "db.internal")
    monkeypatch.setenv(key, "k" * 32)
    status = root_provider_status({"fake_ext": [provider]})
    (entry,) = status.providers
    assert all(s.set for s in entry.settings)
    assert entry.configured is True


def test_resolve_setting_prefers_the_call_sites_default_over_a_declared_one(
    monkeypatch,
):
    """The resolver's order before gate 2: a deployment-set value, then the
    call site's own default; a declared default must not outrank it."""
    name = _name("RESOLVE")
    register_extension_env_vars({name: "declared-default"})
    monkeypatch.delenv(name, raising=False)
    assert env(name) == "declared-default"
    resolved = AbstractStaticProvider.resolve_setting(
        None, "unused", env_var=name, default="call-site-default"
    )
    assert resolved == "call-site-default"

    monkeypatch.setenv(name, "operator-value")
    assert (
        AbstractStaticProvider.resolve_setting(
            None, "unused", env_var=name, default="call-site-default"
        )
        == "operator-value"
    )


def test_resolve_setting_without_a_default_ignores_a_declared_one(monkeypatch):
    name = _name("RESOLVE_NONE")
    register_extension_env_vars({name: "declared-default"})
    monkeypatch.delenv(name, raising=False)
    assert AbstractStaticProvider.resolve_setting(None, "unused", env_var=name) is None

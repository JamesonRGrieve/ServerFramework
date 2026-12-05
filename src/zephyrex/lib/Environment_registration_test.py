# SPDX-License-Identifier: AGPL-3.0-or-later
"""Registering an extension's ``_env`` records its defaults and leaves the
settings alone (2026-12-04). Every registration used to re-validate the
settings singleton from os.environ plus the registered defaults:

- in development, each one generated new secrets, so a token signed before
  the last extension class was defined no longer verified;
- in production, each one re-ran the scan of the loaded extensions' source;
- a settings field an extension also declared took the last declaration's
  default (DATABASE_PORT became 3306, 27017, 1433... by import order, and
  DATABASE_HOST/NAME/PASSWORD were blanked) unless the deployment set it."""

from __future__ import annotations

import uuid

import pytest

from zephyrex.lib import Environment
from zephyrex.lib.Environment import (
    AppSettings,
    env,
    extension_env_defaults,
    register_extension_env_vars,
)


def _name(stem: str) -> str:
    return f"ZX_TEST_{stem}_{uuid.uuid4().hex[:8].upper()}"


def test_registration_leaves_the_settings_singleton_alone():
    before = Environment.settings
    register_extension_env_vars({_name("A"): "x"})
    assert Environment.settings is before


def test_registration_keeps_the_signing_key(monkeypatch):
    """With no JWT_SECRET configured, the key a token was signed with must
    still verify after another extension registers."""
    monkeypatch.delenv("JWT_SECRET", raising=False)
    monkeypatch.setattr(Environment, "settings", AppSettings.model_validate({}))
    signing_key = env("JWT_SECRET")
    root_key = env("ROOT_API_KEY")
    register_extension_env_vars({_name("B"): "y"})
    assert env("JWT_SECRET") == signing_key
    assert env("ROOT_API_KEY") == root_key


def test_a_settings_refresh_keeps_generated_secrets():
    first = AppSettings.model_validate({})
    second = AppSettings.model_validate({})
    assert first.JWT_SECRET == second.JWT_SECRET
    assert first.ROOT_API_KEY == second.ROOT_API_KEY


def test_configured_secrets_are_not_replaced():
    s = AppSettings.model_validate({"JWT_SECRET": "c" * 40, "ROOT_API_KEY": "k" * 40})
    assert s.JWT_SECRET == "c" * 40
    assert s.ROOT_API_KEY == "k" * 40


@pytest.mark.parametrize(
    "field, declared",
    [
        ("DATABASE_PORT", "3306"),
        ("DATABASE_PORT", "27017"),
        ("DATABASE_HOST", ""),
        ("DATABASE_PASSWORD", ""),
        ("DATABASE_TYPE", "postgresql"),
    ],
)
def test_an_extension_cannot_override_a_settings_field(monkeypatch, field, declared):
    monkeypatch.delenv(field, raising=False)
    monkeypatch.setattr(Environment, "settings", AppSettings.model_validate({}))
    configured = env(field)
    register_extension_env_vars({field: declared})
    assert env(field) == configured
    assert field not in extension_env_defaults()


def test_production_registration_does_not_rescan_extension_source(monkeypatch):
    calls = []
    monkeypatch.setattr(
        Environment,
        "_discover_encryption_dependent",
        lambda names: calls.append(names) or set(),
    )
    for name, value in {
        "ENVIRONMENT": "production",
        "JWT_SECRET": "j" * 40,
        "ROOT_API_KEY": "r" * 40,
        "ALLOWED_DOMAINS": "app.example.com",
        "DATABASE_PASSWORD": "a-real-password",
        "DATABASE_SSL": "require",
    }.items():
        monkeypatch.setenv(name, value)
    for stem in "CDE":
        register_extension_env_vars({_name(stem): "z"})
    assert calls == []


def test_defaults_are_recorded_first_declaration_wins():
    name = _name("F")
    register_extension_env_vars({name: "first"})
    register_extension_env_vars({name: "second"})
    assert extension_env_defaults()[name] == "first"


def test_defaults_are_recorded_as_strings():
    name = _name("G")
    register_extension_env_vars({name: 30})
    assert extension_env_defaults()[name] == "30"


def test_a_declared_default_answers_when_unset(monkeypatch):
    """B1 gate 2 (2026-12-04): readers no longer restate a declared default."""
    name = _name("H")
    register_extension_env_vars({name: "declared"})
    assert env(name) == "declared"


def test_the_environment_wins_over_a_declared_default(monkeypatch):
    name = _name("I")
    register_extension_env_vars({name: "declared"})
    monkeypatch.setenv(name, "set")
    assert env(name) == "set"
    monkeypatch.setenv(name, "")
    assert env(name) == "", "an empty value is still a set value"


def test_a_callers_default_wins_over_a_declared_default():
    name = _name("J")
    register_extension_env_vars({name: "declared"})
    assert env(name, "caller") == "caller"


def test_an_undeclared_unset_name_is_empty():
    name = _name("K")
    assert env(name) == ""
    assert env(name, "caller") == "caller"


def test_typed_readers_see_declared_defaults():
    from zephyrex.lib.Environment import env_bool, env_int

    flag, count = _name("L"), _name("M")
    register_extension_env_vars({flag: "true", count: 7})
    assert env_bool(flag) is True
    assert env_int(count) == 7


def test_a_declared_default_never_reaches_a_settings_field(monkeypatch):
    monkeypatch.delenv("DATABASE_PORT", raising=False)
    monkeypatch.setattr(Environment, "settings", AppSettings.model_validate({}))
    configured = env("DATABASE_PORT")
    register_extension_env_vars({"DATABASE_PORT": "27017"})
    assert env("DATABASE_PORT") == configured


def test_empty_and_none_register_nothing():
    before = extension_env_defaults()
    register_extension_env_vars({})
    register_extension_env_vars(None)
    AppSettings.register_env_vars(None)
    assert extension_env_defaults() == before

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Under REGISTRATION_MODE=sso the magic-link extension declines to load: an
sso app listed it and still mounted /v1/auth/magic-link/*, a sign-in path it
does not offer, unless the app trimmed its own extension list per mode (Text
Mutation, 2026-12-04)."""

from zephyrex.extensions.AbstractExtensionProvider import ExtensionRegistry
from zephyrex.lib import Environment


def test_sso_leaves_magic_link_out(monkeypatch):
    # Loading an extension re-reads settings from the environment, as a
    # deployment sets it.
    monkeypatch.setenv("REGISTRATION_MODE", "sso")
    monkeypatch.setattr(Environment.settings, "REGISTRATION_MODE", "sso")
    registry = ExtensionRegistry("auth_magic_link")
    assert "auth_magic_link" not in registry.extension_names
    assert "sso" in registry.declined_extensions["auth_magic_link"]
    # Its email dependency stays out with it: the app lists only magic-link.
    assert "email" not in registry.extension_names


def test_other_modes_load_it(monkeypatch):
    monkeypatch.setenv("REGISTRATION_MODE", "open")
    monkeypatch.setattr(Environment.settings, "REGISTRATION_MODE", "open")
    registry = ExtensionRegistry("auth_magic_link")
    assert "auth_magic_link" in registry.extension_names
    assert "email" in registry.extension_names
    assert registry.declined_extensions == {}


def teardown_module():
    Environment.refresh_settings()

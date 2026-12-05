# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fresh root rotation links the providers the operator configured, not
every provider that declares a default.

A provider counts as configured when any variable it names is set. Since
``env()`` also answers with the default a provider declares in ``_env``
(an email provider's port, an external provider's ``_CURRENCY`` of
``USD``), every provider with such a default counted as configured, and a
fresh root email rotation was seeded with every email provider, Google
first, ahead of the one the operator set up. A declared default is not the
operator's setting."""

import uuid
from typing import Any, Dict

import pytest

from zephyrex.lib import Environment
from zephyrex.logic.BLL_Providers import root_instance_name, root_rotation_seed_links


def provider(name: str, declared: Dict[str, str]) -> Any:
    return type(f"PRV_{name}", (), {"name": name, "_env": declared})


@pytest.fixture
def names(monkeypatch) -> Dict[str, str]:
    """Two providers' variable names: each declares a key with no default
    and a port with one, and the port's default answers ``env()``."""
    suffix = uuid.uuid4().hex[:8].upper()
    made = {
        "set_key": f"PROBE_SET_{suffix}_API_KEY",
        "set_port": f"PROBE_SET_{suffix}_PORT",
        "unset_key": f"PROBE_UNSET_{suffix}_API_KEY",
        "unset_port": f"PROBE_UNSET_{suffix}_PORT",
    }
    for name in made.values():
        monkeypatch.delenv(name, raising=False)
    for port in ("set_port", "unset_port"):
        monkeypatch.setitem(Environment._EXTENSION_ENV_DEFAULTS, made[port], "993")
    return made


def seeded(names: Dict[str, str]) -> set:
    configured = provider("probe_set", {names["set_key"]: "", names["set_port"]: "993"})
    unconfigured = provider(
        "probe_unset", {names["unset_key"]: "", names["unset_port"]: "993"}
    )
    return {
        link["_provider_instance_name"]
        for link in root_rotation_seed_links("probe", [configured, unconfigured])
    }


def test_a_declared_default_does_not_configure_a_provider(names, monkeypatch):
    assert Environment.env(names["unset_port"]) == "993"
    monkeypatch.setenv(names["set_key"], "sk-operator")
    assert seeded(names) == {root_instance_name("probe_set")}


def test_with_nothing_set_nothing_is_seeded(names):
    assert seeded(names) == set()


def test_a_variable_the_operator_set_configures_it(names, monkeypatch):
    monkeypatch.setenv(names["unset_port"], "2525")
    assert seeded(names) == {root_instance_name("probe_unset")}


def test_a_blank_value_does_not_configure_it(names, monkeypatch):
    monkeypatch.setenv(names["unset_key"], "   ")
    assert seeded(names) == set()

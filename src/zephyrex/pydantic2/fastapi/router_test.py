# SPDX-License-Identifier: AGPL-3.0-or-later
"""Routers are keyed by manager name: two managers with one name fail the
build instead of one silently replacing the other's routes.

saml_consumer and saml_provider both declared a manager of one name; in an
app loading both, the consumer's whole REST surface vanished."""

from types import SimpleNamespace
from typing import Any, List, Sequence

import pytest
from fastapi import APIRouter

from zephyrex.pydantic2.fastapi.router import generate_routers_from_model_registry
from zephyrex.pydantic2.fastapi.types import RouterMixin


def _manager(name: str, module: str, prefix: str, **attributes: Any) -> type:
    def router(cls: type, model_registry: Any) -> APIRouter:
        return APIRouter(prefix=prefix)

    return type(
        name,
        (RouterMixin,),
        {"__module__": module, "Router": classmethod(router), **attributes},
    )


def _action_manager(name: str, module: str, prefix: str) -> type:
    """A manager with no model serves custom routes only."""
    return _manager(name, module, prefix, routes_to_register=[])


def _model(manager: type) -> type:
    return type(f"{manager.__name__}Model", (), {"Manager": manager})


def _registry(
    models: List[type], actions: Sequence[type] = (), external: Sequence[type] = ()
):
    return SimpleNamespace(
        bound_models=list(models),
        action_managers=lambda: list(actions),
        external_managers=lambda: list(external),
    )


def test_two_same_named_model_managers_fail_the_build():
    first = _manager("SAMLManager", "ext.saml_consumer.BLL", "/v1/saml/consumer")
    second = _manager("SAMLManager", "ext.saml_provider.BLL", "/v1/saml/provider")
    with pytest.raises(TypeError) as raised:
        generate_routers_from_model_registry(_registry([_model(first), _model(second)]))
    message = str(raised.value)
    assert "ext.saml_consumer.BLL.SAMLManager" in message
    assert "ext.saml_provider.BLL.SAMLManager" in message


def test_a_model_manager_and_an_action_manager_of_one_name_fail_the_build():
    model_manager = _manager("StatusManager", "ext.a", "/v1/a")
    action_manager = _action_manager("StatusManager", "ext.b", "/v1/b")
    with pytest.raises(TypeError, match="Two managers are named StatusManager"):
        generate_routers_from_model_registry(
            _registry([_model(model_manager)], actions=[action_manager])
        )


def test_an_external_manager_colliding_fails_the_build():
    first = _manager("FeedManager", "ext.a", "/v1/a")
    second = _manager("FeedManager", "ext.b", "/v1/b")
    with pytest.raises(TypeError):
        generate_routers_from_model_registry(
            _registry([_model(first)], external=[second])
        )


def test_distinct_managers_each_get_their_router():
    managers = [
        _manager("TeamManager", "ext.a", "/v1/team"),
        _manager("RoleManager", "ext.a", "/v1/role"),
        _manager("ProviderInstanceManager", "ext.b", "/v1/provider/instance"),
    ]
    routers = generate_routers_from_model_registry(
        _registry([_model(m) for m in managers])
    )
    # Longest prefix first, as before.
    assert list(routers) == ["ProviderInstanceManager", "TeamManager", "RoleManager"]


def test_one_manager_shared_by_two_models_is_built_once():
    shared = _manager("SharedManager", "ext.a", "/v1/shared")
    routers = generate_routers_from_model_registry(
        _registry([_model(shared), _model(shared)])
    )
    assert list(routers) == ["SharedManager"]


def test_the_real_registry_builds(server):
    routers = generate_routers_from_model_registry(server.app.state.model_registry)
    assert "TeamManager" in routers and "UserManager" in routers

# SPDX-License-Identifier: AGPL-3.0-or-later
"""ProviderInstanceModel.get_setting reads the instance's setting rows."""

import uuid

import pytest

from zephyrex.lib.Environment import env
from zephyrex.lib.QueryBudget import query_scope
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceModel,
    ProviderInstanceSettingManager,
    ProviderManager,
)
from zephyrex.pydantic2.registry import ModelRegistry


@pytest.fixture
def instance(isolated_extension_server) -> ProviderInstanceModel:
    """A provider instance of its own in a freshly built app (the app
    database outlives a test, so nothing seeded is relied on)."""
    isolated_extension_server("email")
    registry = ModelRegistry.attached()
    assert registry is not None
    root = env("ROOT_ID")
    provider = ProviderManager(model_registry=registry, requester_id=root).create(
        name=f"settings_provider_{uuid.uuid4().hex}"
    )
    created = ProviderInstanceManager(
        model_registry=registry, requester_id=root
    ).create(name=f"settings_instance_{uuid.uuid4().hex}", provider_id=provider.id)
    return ProviderInstanceModel.model_validate(created, from_attributes=True)


def _add_setting(instance: ProviderInstanceModel, key: str, value: str) -> None:
    ProviderInstanceSettingManager(
        model_registry=ModelRegistry.attached(), requester_id=env("ROOT_ID")
    ).create(provider_instance_id=instance.id, key=key, value=value)


def test_returns_the_instance_setting(instance):
    _add_setting(instance, "from_email", "billing@example.com")

    assert instance.get_setting("from_email") == "billing@example.com"


def test_returns_the_default_for_a_missing_setting(instance):
    assert instance.get_setting("from_email") is None
    assert instance.get_setting("from_email", "x@example.com") == "x@example.com"


def test_many_instances_settings_are_one_read(instance):
    manager = ProviderInstanceManager(
        model_registry=ModelRegistry.attached(), requester_id=env("ROOT_ID")
    )
    others = [
        manager.create(
            name=f"settings_instance_{uuid.uuid4().hex}",
            provider_id=instance.provider_id,
        )
        for _ in range(3)
    ]
    _add_setting(instance, "from_email", "first@example.com")
    _add_setting(others[0], "from_email", "second@example.com")
    _add_setting(others[1], "reply_to", "other@example.com")
    ids = [str(each.id) for each in (instance, *others)]

    with query_scope("settings", mode="log") as report:
        found = ProviderInstanceModel.settings_of(ids, "from_email")

    assert found == {ids[0]: "first@example.com", ids[1]: "second@example.com"}
    assert report is not None and report.statements == 1
    assert ProviderInstanceModel.settings_of([], "from_email") == {}


def test_ignores_other_keys(instance):
    _add_setting(instance, "reply_to", "support@example.com")

    assert instance.get_setting("from_email") is None

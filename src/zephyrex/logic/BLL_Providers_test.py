# SPDX-License-Identifier: AGPL-3.0-or-later
import uuid

import pytest
from zephyrex.testing.fake import lazy_faker
from fastapi import HTTPException

from zephyrex.AbstractTest import ParentEntity
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractBLLTest import AbstractBLLTest
from zephyrex.logic.BLL_Providers import (
    ProviderExtensionAbilityManager,
    ProviderExtensionManager,
    ProviderInstanceExtensionAbilityManager,
    ProviderInstanceManager,
    ProviderInstanceSettingManager,
    ProviderInstanceUsageManager,
    ProviderManager,
    RotationManager,
    RotationProviderInstanceManager,
)

# Initialize faker for generating test data once
faker = lazy_faker()


class TestProviderManager(AbstractBLLTest):
    class_under_test = ProviderManager
    create_fields = {
        "name": f"Test Provider {faker.word()}",
        "agent_settings_json": '{"test_setting": "test_value"}',
        "system": False,
    }
    update_fields = {
        "name": f"Updated Provider {faker.word()}",
        "agent_settings_json": '{"updated_setting": "updated_value"}',
    }
    unique_fields = ["name"]


class TestProviderExtensionManager(AbstractBLLTest):
    class_under_test = ProviderExtensionManager
    create_fields = {
        "provider_id": None,  # Will be set by parent entity
        "extension_id": None,  # Will be set by parent entity
    }
    update_fields: dict[str, str] = (
        {}
    )  # No meaningful updates for this relationship  # type: ignore[var-annotated]
    unique_fields: list[str] = (
        []
    )  # No unique fields for this junction table  # type: ignore[var-annotated]
    parent_entities = [
        ParentEntity(
            name="provider",
            foreign_key="provider_id",
            test_class=TestProviderManager,
        ),
        ParentEntity(
            name="extension",
            foreign_key="extension_id",
            test_class=lambda: __import__(
                "zephyrex.logic.BLL_Extensions_test", fromlist=["TestExtensionManager"]
            ).TestExtensionManager(),
        ),
    ]


class TestProviderExtensionAbilityManager(AbstractBLLTest):
    class_under_test = ProviderExtensionAbilityManager
    create_fields = {
        "provider_extension_id": None,  # Will be set by parent entity
        "ability_id": None,  # Will be set by parent entity
    }
    update_fields: dict[str, str] = (
        {}
    )  # No meaningful updates for this relationship  # type: ignore[var-annotated]
    unique_fields: list[str] = (
        []
    )  # No unique fields for this junction table  # type: ignore[var-annotated]
    parent_entities = [
        ParentEntity(
            name="provider_extension",
            foreign_key="provider_extension_id",
            test_class=TestProviderExtensionManager,
        ),
        ParentEntity(
            name="ability",
            foreign_key="ability_id",
            test_class=lambda: __import__(
                "zephyrex.logic.BLL_Extensions_test", fromlist=["TestAbilityManager"]
            ).TestAbilityManager(),
        ),
    ]


class TestProviderInstanceManager(AbstractBLLTest):
    class_under_test = ProviderInstanceManager
    create_fields = {
        "name": f"Test Provider Instance {faker.word()}",
        "provider_id": None,  # Will be set by parent entity
        "model_name": "test-model",
        "api_key": faker.uuid4(),
    }
    update_fields = {
        "name": f"Updated Provider Instance {faker.word()}",
        "model_name": "updated-model",
        "api_key": faker.uuid4(),
    }
    unique_fields = ["name"]
    parent_entities = [
        ParentEntity(
            name="provider",
            foreign_key="provider_id",
            test_class=TestProviderManager,
        ),
    ]

    def _provider_id(self, model_registry) -> str:
        with ProviderManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ) as providers:
            return str(providers.create(name=f"Scope Provider {uuid.uuid4()}").id)

    @pytest.mark.parametrize("scope", ["root", "system"])
    def test_only_the_operator_creates_operator_scoped_instances(
        self, admin_a, server, model_registry, scope
    ):
        """An extension may trust what a root- or system-scoped instance
        vouches for (a keytab, a signing key), so a user may not make one."""
        provider_id = self._provider_id(model_registry)
        with ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as instances:
            with pytest.raises(HTTPException) as refused:
                instances.create(
                    name=f"Claimed {uuid.uuid4()}", provider_id=provider_id, scope=scope
                )
            assert refused.value.status_code == 403
            mine = instances.create(
                name=f"Mine {uuid.uuid4()}", provider_id=provider_id
            )
            with pytest.raises(HTTPException) as refused:
                instances.update(mine.id, scope=scope)
            assert refused.value.status_code == 403
        with ProviderInstanceManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ) as instances:
            made = instances.create(
                name=f"Operator {uuid.uuid4()}", provider_id=provider_id, scope=scope
            )
            assert made.scope == scope

    def test_an_instance_names_only_its_creator_as_user(
        self, admin_a, admin_b, server, model_registry
    ):
        provider_id = self._provider_id(model_registry)
        with ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as instances:
            with pytest.raises(HTTPException) as refused:
                instances.create(
                    name=f"Theirs {uuid.uuid4()}",
                    provider_id=provider_id,
                    user_id=admin_b.id,
                )
            assert refused.value.status_code == 403

    def test_an_instance_can_be_disabled(self, admin_a, server, model_registry):
        provider_id = self._provider_id(model_registry)
        with ProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as instances:
            made = instances.create(name=f"Off {uuid.uuid4()}", provider_id=provider_id)
            assert instances.update(made.id, enabled=False).enabled is False


class TestProviderInstanceUsageManager(AbstractBLLTest):
    class_under_test = ProviderInstanceUsageManager
    create_fields = {
        "provider_instance_id": None,  # Will be set by parent entity
        "key": "input_tokens",
        "value": 100,
    }
    update_fields = {
        "key": "output_tokens",
        "value": 200,
    }
    unique_fields = ["key"]
    parent_entities = [
        ParentEntity(
            name="provider_instance",
            foreign_key="provider_instance_id",
            test_class=TestProviderInstanceManager,
        ),
    ]


class TestProviderInstanceSettingManager(AbstractBLLTest):
    class_under_test = ProviderInstanceSettingManager
    create_fields = {
        "provider_instance_id": None,  # Will be set by parent entity
        "key": f"test_key_{faker.word()}",
        "value": faker.sentence(),
    }
    update_fields = {
        "value": f"Updated {faker.sentence()}",
    }
    unique_fields = ["key"]
    parent_entities = [
        ParentEntity(
            name="provider_instance",
            foreign_key="provider_instance_id",
            test_class=TestProviderInstanceManager,
        ),
    ]


class TestProviderInstanceExtensionAbilityManager(AbstractBLLTest):
    class_under_test = ProviderInstanceExtensionAbilityManager
    create_fields = {
        "provider_instance_id": None,  # Will be set by parent entity
        "provider_extension_ability_id": None,  # Will be set by parent entity
        "state": True,
        "forced": False,
    }
    update_fields = {
        "state": False,
        "forced": True,
    }
    unique_fields: list[str] = (
        []
    )  # No unique fields for this junction table  # type: ignore[var-annotated]
    parent_entities = [
        ParentEntity(
            name="provider_instance",
            foreign_key="provider_instance_id",
            test_class=TestProviderInstanceManager,
        ),
        ParentEntity(
            name="provider_extension_ability",
            foreign_key="provider_extension_ability_id",
            test_class=TestProviderExtensionAbilityManager,
        ),
    ]


class TestRotationManager(AbstractBLLTest):
    class_under_test = RotationManager
    create_fields = {
        "name": f"Test Rotation {faker.word()}",
        "description": faker.paragraph(),
    }
    update_fields = {
        "name": f"Updated Rotation {faker.word()}",
        "description": f"Updated {faker.paragraph()}",
    }
    unique_fields = ["name"]


class TestRotationProviderInstanceManager(AbstractBLLTest):
    class_under_test = RotationProviderInstanceManager
    create_fields = {
        "rotation_id": None,  # Will be set by parent entity
        "provider_instance_id": None,  # Will be set by parent entity
        "parent_id": None,  # Optional, will be set in _update if needed
    }
    update_fields = {
        "parent_id": None,  # Will be set in _update
    }
    parent_entities = [
        ParentEntity(
            name="rotation",
            foreign_key="rotation_id",
            test_class=TestRotationManager,
        ),
        ParentEntity(
            name="provider_instance",
            foreign_key="provider_instance_id",
            test_class=TestProviderInstanceManager,
        ),
    ]
    unique_fields = ["rotation_id"]

    def _update(self, user_id=None, team_id=None, server=None, model_registry=None):
        """Override to create a parent rotation instance first."""
        # Create a parent using the standard entity creation
        manager = self.class_under_test(
            requester_id=user_id or self.root_id,
            target_team_id=team_id,
            model_registry=model_registry or self.model_registry,
        )
        parent_data = self.build_entities(
            server or self.server, user_id=user_id, team_id=team_id
        )[0]
        parent = manager.create(**parent_data)
        self.parent_id = parent.id
        self.tracked_entities["parent"] = parent

        # Update original update_fields with parent ID
        self.update_fields["parent_id"] = self.parent_id

        # Call the original update method from AbstractBLLTest
        return super()._update(user_id, team_id, model_registry=model_registry)

    @staticmethod
    def _rotation_and_instance(model_registry, owner_id: str, provider_id: str):
        with RotationManager(
            requester_id=owner_id, model_registry=model_registry
        ) as rotations:
            rotation = rotations.create(name=f"Rotation {uuid.uuid4()}")
        with ProviderInstanceManager(
            requester_id=owner_id, model_registry=model_registry
        ) as instances:
            instance = instances.create(
                name=f"Instance {uuid.uuid4()}", provider_id=provider_id
            )
        return rotation, instance

    @pytest.fixture
    def provider_id(self, model_registry) -> str:
        with ProviderManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ) as providers:
            return str(providers.create(name=f"Link Provider {uuid.uuid4()}").id)

    def test_an_invisible_instance_cannot_join_your_rotation(
        self, admin_a, admin_b, server, model_registry, provider_id
    ):
        """The rotation and instance were checked as ROOT, so a user could
        put another user's instance (and its credentials) into their own
        rotation. An instance the requester cannot see is not found."""
        rotation, _ = self._rotation_and_instance(
            model_registry, admin_a.id, provider_id
        )
        _, theirs = self._rotation_and_instance(model_registry, admin_b.id, provider_id)
        with RotationProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as links:
            with pytest.raises(HTTPException) as refused:
                links.create(rotation_id=rotation.id, provider_instance_id=theirs.id)
            assert refused.value.status_code == 404
            assert links.list(rotation_id=rotation.id) == []

    def test_an_invisible_instance_cannot_replace_yours(
        self, admin_a, admin_b, server, model_registry, provider_id
    ):
        rotation, mine = self._rotation_and_instance(
            model_registry, admin_a.id, provider_id
        )
        _, theirs = self._rotation_and_instance(model_registry, admin_b.id, provider_id)
        with RotationProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as links:
            link = links.create(rotation_id=rotation.id, provider_instance_id=mine.id)
            with pytest.raises(HTTPException) as refused:
                links.update(link.id, provider_instance_id=theirs.id)
            assert refused.value.status_code == 404
            assert links.get(id=link.id).provider_instance_id == mine.id

    def test_your_own_instance_joins_your_rotation(
        self, admin_a, server, model_registry, provider_id
    ):
        rotation, mine = self._rotation_and_instance(
            model_registry, admin_a.id, provider_id
        )
        with RotationProviderInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ) as links:
            link = links.create(rotation_id=rotation.id, provider_instance_id=mine.id)
            assert link.provider_instance_id == mine.id
            assert link.rotation_id == rotation.id

    def test_root_links_any_instance(
        self, admin_a, admin_b, server, model_registry, provider_id
    ):
        rotation, _ = self._rotation_and_instance(
            model_registry, admin_a.id, provider_id
        )
        _, theirs = self._rotation_and_instance(model_registry, admin_b.id, provider_id)
        with RotationProviderInstanceManager(
            requester_id=env("ROOT_ID"), model_registry=model_registry
        ) as links:
            link = links.create(rotation_id=rotation.id, provider_instance_id=theirs.id)
            assert link.provider_instance_id == theirs.id

# SPDX-License-Identifier: AGPL-3.0-or-later
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from zephyrex.database.StaticPermissions import ROOT_ID
from zephyrex.pydantic2.sqlalchemy import DatabaseMixin
from zephyrex.logic.AbstractLogicManager.manager import CachedRequester
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    HookContext,
    HookTiming,
    NumericalSearchModel,
    StringSearchModel,
    UpdateMixinModel,
    hook_bll,
)


# Mock Database Model that simulates the current BLL architecture
class MockDBModel:
    """
    Mock database model that simulates AbstractDatabaseEntity behavior
    for testing business logic managers without requiring actual database operations.
    """

    # Class-level store to remember entities between operations
    _entity_store = {}  # type: ignore[var-annotated]

    # Define class attributes that will be accessible via hasattr/getattr
    id = MagicMock()
    name = MagicMock()
    description = MagicMock()
    created_at = MagicMock()
    created_at.__gt__.return_value = True
    created_by_user_id = MagicMock()
    updated_at = MagicMock()
    updated_at.__lt__.return_value = True
    updated_by_user_id = MagicMock()
    user_id = MagicMock()
    count = MagicMock()
    count.__gt__.return_value = True
    value = MagicMock()
    is_active = MagicMock()

    @classmethod
    def create(
        cls,
        requester_id,
        db=None,
        db_manager=None,
        model_registry=None,
        return_type="dict",
        override_dto=None,
        **kwargs,
    ):
        """Mock create method that returns a basic entity"""
        mock_entity = MagicMock()
        mock_entity.id = str(uuid.uuid4())
        mock_entity.created_at = datetime.now()
        mock_entity.created_by_user_id = requester_id
        mock_entity.updated_at = mock_entity.created_at
        mock_entity.updated_by_user_id = requester_id

        # Set any provided kwargs as attributes on the mock entity
        for key, value in kwargs.items():
            setattr(mock_entity, key, value)

        # Store the entity for future updates
        cls._entity_store[mock_entity.id] = mock_entity

        # Return DTO if requested
        if override_dto and return_type == "dto":
            # Create DTO data with all the entity attributes
            # Handle MagicMock values properly
            name_value = getattr(mock_entity, "name", "Test Entity")
            if hasattr(name_value, "_mock_name"):  # It's a MagicMock
                name_value = "Test Entity"

            description_value = getattr(mock_entity, "description", "Test Description")
            if hasattr(description_value, "_mock_name"):  # It's a MagicMock
                description_value = "Test Description"

            dto_data = {
                "id": mock_entity.id,
                "created_at": mock_entity.created_at,
                "created_by_user_id": mock_entity.created_by_user_id,
                "name": name_value,
                "description": description_value,
                "updated_at": mock_entity.updated_at,
                "updated_by_user_id": mock_entity.updated_by_user_id,
            }

            # Add any additional kwargs that were passed (including hook modifications)
            for key, value in kwargs.items():
                if key not in dto_data:
                    dto_data[key] = value

            # Create the DTO
            dto = override_dto(**dto_data)

            # Try to set additional attributes directly on the DTO for testing
            for key, value in kwargs.items():
                if key not in [
                    "id",
                    "created_at",
                    "created_by_user_id",
                    "name",
                    "description",
                    "updated_at",
                    "updated_by_user_id",
                ]:
                    try:
                        setattr(dto, key, value)
                    except (ValueError, AttributeError):
                        # If direct setting fails, use private attribute for testing
                        setattr(dto, f"_{key}", value)

            return dto

        return mock_entity

    @classmethod
    def get(
        cls,
        requester_id,
        db=None,
        db_manager=None,
        model_registry=None,
        return_type="dict",
        override_dto=None,
        options=None,
        **kwargs,
    ):
        """Mock get method that returns a basic entity"""
        entity_id = kwargs.get("id", str(uuid.uuid4()))

        # Check if entity exists in store
        if entity_id in cls._entity_store:
            mock_entity = cls._entity_store[entity_id]
        else:
            # Create new entity if not found
            mock_entity = MagicMock()
            mock_entity.id = entity_id
            mock_entity.name = "Test Item"
            mock_entity.description = "Test Description"
            mock_entity.created_at = datetime.now()
            mock_entity.created_by_user_id = requester_id
            mock_entity.updated_at = mock_entity.created_at
            mock_entity.updated_by_user_id = requester_id
            cls._entity_store[entity_id] = mock_entity

        # Return DTO if requested
        if return_type == "dto" and override_dto:
            return override_dto(
                id=mock_entity.id,
                name=getattr(mock_entity, "name", "Test Item"),
                description=getattr(mock_entity, "description", "Test Description"),
                created_at=mock_entity.created_at,
                created_by_user_id=mock_entity.created_by_user_id,
                updated_at=mock_entity.updated_at,
                updated_by_user_id=mock_entity.updated_by_user_id,
            )
        return mock_entity

    @classmethod
    def list(
        cls,
        requester_id,
        db=None,
        db_manager=None,
        model_registry=None,
        return_type="dict",
        override_dto=None,
        options=None,
        order_by=None,
        limit=None,
        offset=None,
        filters=None,
        **kwargs,
    ):
        """Mock list method that returns a list of basic entities"""
        results = []
        for i in range(5):
            mock_entity = MagicMock()
            mock_entity.id = str(uuid.uuid4())
            mock_entity.name = f"Test Item {i}"
            mock_entity.description = f"Test Description {i}"
            mock_entity.created_at = datetime.now()
            mock_entity.created_by_user_id = requester_id
            mock_entity.updated_at = mock_entity.created_at
            mock_entity.updated_by_user_id = requester_id
            mock_entity.count = i + 1

            # Return DTO if requested
            if return_type == "dto" and override_dto:
                results.append(
                    override_dto(
                        id=mock_entity.id,
                        name=mock_entity.name,
                        description=mock_entity.description,
                        created_at=mock_entity.created_at,
                        created_by_user_id=mock_entity.created_by_user_id,
                        updated_at=mock_entity.updated_at,
                        updated_by_user_id=mock_entity.updated_by_user_id,
                        count=mock_entity.count,
                    )
                )
            else:
                results.append(mock_entity)
        return results

    @classmethod
    def update(
        cls,
        requester_id,
        db=None,
        db_manager=None,
        model_registry=None,
        return_type="dict",
        override_dto=None,
        new_properties=None,
        id=None,
        **kwargs,
    ):
        """Mock update method that returns an updated entity"""
        if new_properties is None:
            new_properties = kwargs

        # Get existing entity from store or create a new one
        if id in cls._entity_store:
            mock_entity = cls._entity_store[id]
            # Update the timestamp and user
            mock_entity.updated_at = datetime.now()
            mock_entity.updated_by_user_id = requester_id
        else:
            # Create new entity if not found
            mock_entity = MagicMock()
            mock_entity.id = id
            mock_entity.created_at = datetime.now() - timedelta(days=1)
            mock_entity.created_by_user_id = requester_id
            mock_entity.updated_at = datetime.now()
            mock_entity.updated_by_user_id = requester_id
            cls._entity_store[id] = mock_entity

        # Apply the new properties
        for key, value in new_properties.items():
            setattr(mock_entity, key, value)

        # Return DTO if requested
        if return_type == "dto" and override_dto:
            return override_dto(
                id=mock_entity.id,
                name=getattr(mock_entity, "name", None),
                description=getattr(mock_entity, "description", None),
                created_at=mock_entity.created_at,
                created_by_user_id=mock_entity.created_by_user_id,
                updated_at=mock_entity.updated_at,
                updated_by_user_id=mock_entity.updated_by_user_id,
            )
        return mock_entity

    @classmethod
    def delete(
        cls,
        requester_id,
        db=None,
        db_manager=None,
        model_registry=None,
        id=None,
        **kwargs,
    ):
        """Mock delete method that does nothing but doesn't raise an error"""
        # Remove from store if it exists
        if id in cls._entity_store:
            del cls._entity_store[id]

    @classmethod
    def clear_store(cls):
        """Clear the entity store - useful for test cleanup"""
        cls._entity_store.clear()


# Test Models - Using real BLL pattern with DatabaseMixin
class AbstractDbBaseEntityTestModel(ApplicationModel, UpdateMixinModel, DatabaseMixin):
    name: Optional[str] = Field(None, description="The name")
    description: Optional[str] = Field(None, description="description")
    user_id: Optional[str] = Field(None, description="user_id")
    team_id: Optional[str] = Field(None, description="team_id")
    count: Optional[int] = Field(None)

    class Create(BaseModel):
        name: str
        description: Optional[str] = None

    class Update(BaseModel):
        name: Optional[str] = Field(None, description="name")
        description: Optional[str] = Field(None, description="description")

    class Search(ApplicationModel.Search):
        name: Optional[StringSearchModel] = None
        count: Optional[NumericalSearchModel] = None
        updated_at: Optional[DateSearchModel] = None
        created_at: Optional[DateSearchModel] = None


# Test Manager - Using simple BLL pattern without complex initialization
class BaseManagerForTest(AbstractBLLManager):
    Model = AbstractDbBaseEntityTestModel

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] = None,
        target_team_id: Optional[str] = None,
        parent: Optional[Any] = None,
        model_registry=None,
    ):
        """Test-specific initialization using model_registry pattern"""
        if model_registry is None:
            raise ValueError("model_registry is required for tests")

        self.model_registry = model_registry
        self.requester_id = requester_id
        self.target_id = target_id
        self.target_team_id = target_team_id

        self.requester = CachedRequester(id=requester_id)
        self._target_user = None
        self._target_team = None
        self._target = None
        self._target_loaded = False
        self._parent = parent

        # Initialize any search transformers
        self._register_search_transformers()

    @property
    def db(self) -> Session:
        """Property that returns a database session from ModelRegistry."""
        return self.model_registry.DB.session()  # type: ignore[no-any-return]

    @property
    def DB(self):
        """Get the SQLAlchemy model using ModelRegistry."""
        return self.Model.DB(self.model_registry.DB.manager.Base)

    @property
    def target_user_id(self) -> Optional[str]:
        """Get target user ID for backward compatibility."""
        return self.target_id if self.target_id else self.requester.id

    def _register_search_transformers(self):
        """Register search transformers for the test model."""
        self.register_search_transformer("name", self._transform_name_search)
        self.register_search_transformer(
            "description", self._transform_description_search
        )
        self.register_search_transformer("named", self._transform_named_search)

    def _transform_named_search(self, value):
        """``named``, a search key with no column of its own: the exact name."""
        return [self.DB.name == value["eq"]]

    def _transform_name_search(self, value):
        """Transform name search parameters into SQLAlchemy filters."""
        return self._transform_string_field_search(self.DB.name, value)

    def _transform_description_search(self, value):
        """Transform description search parameters into SQLAlchemy filters."""
        return self._transform_string_field_search(self.DB.description, value)

    def _transform_string_field_search(self, column, value):
        """Helper method to transform string search parameters into SQLAlchemy filters."""
        if not isinstance(value, dict):
            return []

        filters = []
        if "inc" in value:
            filters.append(column.ilike(f"%{value['inc']}%"))
        if "sw" in value:
            filters.append(column.ilike(f"{value['sw']}%"))
        if "ew" in value:
            filters.append(column.ilike(f"%{value['ew']}"))
        if "eq" in value:
            filters.append(column == value["eq"])
        return filters


# Hook test tracking variables
class HookTracker:
    def __init__(self):
        self.reset()

    def reset(self):
        self.calls = []
        self.contexts = []
        self.errors = []

    def record_call(self, hook_name: str, context: HookContext):
        self.calls.append(hook_name)
        self.contexts.append(context)


# Global hook tracker for tests
hook_tracker = HookTracker()


# Hook functions for testing
def class_level_before_hook(context: HookContext) -> None:
    """Test class-level before hook"""
    hook_tracker.record_call(f"class_before_{context.method_name}", context)
    if context.timing == HookTiming.BEFORE and context.method_name in [
        "create",
        "get",
        "list",
        "update",
        "delete",
    ]:
        context.kwargs["hook_processed"] = True


def class_level_after_hook(context: HookContext) -> None:
    """Test class-level after hook"""
    hook_tracker.record_call(f"class_after_{context.method_name}", context)


def method_specific_before_hook(context: HookContext) -> None:
    """Test method-specific before hook"""
    hook_tracker.record_call("method_before_create", context)
    if "name" in context.kwargs:
        context.kwargs["name"] = f"Hook-{context.kwargs['name']}"


def method_specific_after_hook(context: HookContext) -> None:
    """Test method-specific after hook"""
    hook_tracker.record_call("method_after_create", context)
    if context.result and hasattr(context.result, "description"):
        context.result.description = f"Modified by hook: {context.result.description}"


def priority_hook_1(context: HookContext) -> None:
    """Priority 1 hook (should run first)"""
    hook_tracker.record_call("priority_1", context)


def priority_hook_5(context: HookContext) -> None:
    """Priority 5 hook (should run second)"""
    hook_tracker.record_call("priority_5", context)


def priority_hook_10(context: HookContext) -> None:
    """Priority 10 hook (should run third)"""
    hook_tracker.record_call("priority_10", context)


def conditional_hook(context: HookContext) -> None:
    """Conditional hook that only runs under specific conditions"""
    hook_tracker.record_call("conditional_hook", context)


def condition_with_name(context: HookContext) -> bool:
    """Condition function that checks for name in kwargs"""
    return "name" in context.kwargs and context.kwargs["name"] == "conditional_test"


def skip_method_hook(context: HookContext) -> None:
    """Hook that skips method execution"""
    hook_tracker.record_call("skip_method_hook", context)
    context.skip_method()
    context.set_result({"skipped": True, "reason": "Skipped by hook"})


def error_hook(context: HookContext) -> None:
    """Hook that raises an error"""
    hook_tracker.record_call("error_hook", context)
    raise ValueError("Test hook error")


def timing_aware_hook(context: HookContext) -> None:
    """Hook that behaves differently based on timing"""
    if context.timing == HookTiming.BEFORE:
        hook_tracker.record_call("timing_before", context)
        context.condition_data["start_time"] = datetime.now()
    elif context.timing == HookTiming.AFTER:
        hook_tracker.record_call("timing_after", context)
        start_time = context.condition_data.get("start_time")
        if start_time:
            context.condition_data["duration"] = datetime.now() - start_time


# Tests
class TestAbstractLogicManager:
    """Test AbstractLogicManager using standard pytest infrastructure"""

    @pytest.fixture(autouse=True)
    def setup_test(self, mock_server):
        """Set up test environment with mock database session"""
        # Reset hook tracker
        hook_tracker.reset()

        # Get database session and manager from mock server
        self.db = mock_server.app.state.model_registry.database_manager.get_session()
        self.db_manager = mock_server.app.state.model_registry.database_manager
        self.model_registry = getattr(mock_server.app.state, "model_registry", None)

        # Ensure the test model is registered with the shared model registry
        if self.model_registry and not self.model_registry.is_model_bound(
            AbstractDbBaseEntityTestModel
        ):
            was_locked = self.model_registry.is_committed()
            try:
                if was_locked:
                    self.model_registry._locked = False
                self.model_registry.bound_models.add(AbstractDbBaseEntityTestModel)
                self.model_registry.model_metadata.setdefault(
                    AbstractDbBaseEntityTestModel, {}
                )
                self.model_registry.utility.register_model(
                    AbstractDbBaseEntityTestModel
                )
                if not hasattr(AbstractDbBaseEntityTestModel, "Network"):
                    self.model_registry._generate_network_class(
                        AbstractDbBaseEntityTestModel
                    )
            finally:
                if was_locked:
                    self.model_registry._locked = True

        # Ensure the test table exists with correct structure
        try:
            test_model = AbstractDbBaseEntityTestModel.DB(self.db_manager.Base)
            # Drop the table if it exists and recreate it with the correct structure
            test_model.metadata.drop_all(
                bind=self.db.bind, tables=[test_model.__table__]
            )
            test_model.metadata.create_all(
                bind=self.db.bind, tables=[test_model.__table__]
            )
        except Exception as e:
            # If there's an error creating the table, we'll continue
            # The server setup should have handled table creation
            pass

        # Create manager instances using the model registry
        self.base_manager = BaseManagerForTest(
            requester_id=ROOT_ID,
            target_id="user2",
            target_team_id="team1",
            model_registry=self.model_registry,
        )

        yield

        # Clear any registered hooks to prevent test interference
        if hasattr(BaseManagerForTest, "_hook_registry"):
            BaseManagerForTest._hook_registry.clear()

        hook_tracker.reset()

        # Close database session
        if self.db:
            self.db.close()

    def test_manager_initialization(self):
        """Test that manager initializes correctly with proper attributes."""
        assert self.base_manager.requester_id == ROOT_ID
        assert self.base_manager.target_id == "user2"
        assert self.base_manager.target_team_id == "team1"
        assert self.base_manager.db is not None

    def test_target_user_id_backward_compatibility(self):
        """Test that target_user_id property works for backward compatibility."""
        assert self.base_manager.target_user_id == "user2"

        # Test with no target_id
        manager = BaseManagerForTest(
            requester_id=ROOT_ID, model_registry=self.model_registry
        )
        assert manager.target_user_id == ROOT_ID

    def test_hook_context_creation(self):
        """Test HookContext creation and properties"""
        context = HookContext(
            manager=self.base_manager,
            method_name="create",
            args=("arg1", "arg2"),
            kwargs={"name": "test", "description": "test desc"},
            timing=HookTiming.BEFORE,
        )

        assert context.manager == self.base_manager
        assert context.method_name == "create"
        assert context.args == ["arg1", "arg2"]
        assert context.kwargs == {"name": "test", "description": "test desc"}
        assert context.timing == HookTiming.BEFORE
        assert context.result is None
        assert context.condition_data == {}
        assert not context.skip_execution

    def test_hook_context_argument_modification(self):
        """Test that HookContext allows argument modification"""
        context = HookContext(
            manager=self.base_manager,
            method_name="create",
            args=["original_arg"],
            kwargs={"name": "original_name"},
            timing=HookTiming.BEFORE,
        )

        # Modify arguments
        context.args.append("new_arg")
        context.kwargs["name"] = "modified_name"
        context.kwargs["new_field"] = "new_value"

        assert context.args == ["original_arg", "new_arg"]
        assert context.kwargs["name"] == "modified_name"
        assert context.kwargs["new_field"] == "new_value"

    def test_hook_context_result_modification(self):
        """Test HookContext result modification"""
        context = HookContext(
            manager=self.base_manager,
            method_name="create",
            args=[],
            kwargs={},
            timing=HookTiming.AFTER,
        )

        # Set and modify result
        original_result = {"id": "123", "name": "test"}
        context.set_result(original_result)
        assert context.modified_result == original_result

        # Modify result
        modified_result = {"id": "123", "name": "test", "modified": True}
        context.set_result(modified_result)
        assert context.modified_result == modified_result

    def test_hook_context_skip_method(self):
        """Test HookContext method skipping"""
        context = HookContext(
            manager=self.base_manager,
            method_name="create",
            args=[],
            kwargs={},
            timing=HookTiming.BEFORE,
        )

        assert not context.skip_execution
        context.skip_method()
        assert context.skip_execution

    def test_class_level_hook_registration(self):
        """Test registering class-level hooks"""
        # Register class-level hooks using new syntax
        hook_bll(BaseManagerForTest, timing=HookTiming.BEFORE, priority=10)(
            class_level_before_hook
        )
        hook_bll(BaseManagerForTest, timing=HookTiming.AFTER, priority=20)(
            class_level_after_hook
        )

        # Execute a method that should trigger hooks
        entity = self.base_manager.create(name="Test Entity")

        # Verify hooks were called
        assert "class_before_create" in hook_tracker.calls
        assert "class_after_create" in hook_tracker.calls

        # Verify the entity was created successfully
        assert entity is not None
        assert entity.name == "Test Entity"

    def test_method_specific_hook_registration(self):
        """Test registering method-specific hooks using method references"""
        # Register method-specific hooks
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=15)(
            method_specific_before_hook
        )
        hook_bll(BaseManagerForTest.create, timing=HookTiming.AFTER, priority=25)(
            method_specific_after_hook
        )

        # Execute create method
        entity = self.base_manager.create(
            name="Original Name", description="Original Description"
        )

        # Verify hooks were called
        assert "method_before_create" in hook_tracker.calls
        assert "method_after_create" in hook_tracker.calls

        # Verify the entity was created with hook modifications
        assert entity.name == "Hook-Original Name"

    def test_hook_priority_ordering(self):
        """Test that hooks execute in priority order"""
        # Register hooks with different priorities
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=1)(
            priority_hook_1
        )
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=10)(
            priority_hook_10
        )
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=5)(
            priority_hook_5
        )

        # Execute method
        self.base_manager.create(name="Priority Test")

        # Verify hooks were called in priority order
        priority_calls = [
            call for call in hook_tracker.calls if call.startswith("priority_")
        ]
        assert priority_calls == ["priority_1", "priority_5", "priority_10"]

    def test_conditional_hook_execution(self):
        """Test conditional hook execution"""
        # Register conditional hook
        hook_bll(
            BaseManagerForTest.create,
            timing=HookTiming.BEFORE,
            priority=10,
            condition=condition_with_name,
        )(conditional_hook)

        # Test 1: Condition not met
        self.base_manager.create(name="regular_test")
        assert "conditional_hook" not in hook_tracker.calls

        # Reset tracker
        hook_tracker.reset()

        # Test 2: Condition met
        self.base_manager.create(name="conditional_test")
        assert "conditional_hook" in hook_tracker.calls

    def test_hook_method_skipping(self):
        """Test that hooks can skip method execution"""
        # Register hook that skips method
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=10)(
            skip_method_hook
        )

        # Execute method
        result = self.base_manager.create(name="Skip Test")

        # Verify hook was called
        assert "skip_method_hook" in hook_tracker.calls

        # Verify method was skipped and custom result returned
        assert result == {"skipped": True, "reason": "Skipped by hook"}

    def test_timing_aware_hooks(self):
        """Test hooks that use both BEFORE and AFTER timing"""
        # Register the same hook for both timings
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=10)(
            timing_aware_hook
        )
        hook_bll(BaseManagerForTest.create, timing=HookTiming.AFTER, priority=10)(
            timing_aware_hook
        )

        # Execute method
        self.base_manager.create(name="Timing Test")

        # Verify both timing hooks were called
        assert "timing_before" in hook_tracker.calls
        assert "timing_after" in hook_tracker.calls

        # Verify timing_before was called before timing_after
        before_index = hook_tracker.calls.index("timing_before")
        after_index = hook_tracker.calls.index("timing_after")
        assert before_index < after_index

    def test_hook_error_handling(self):
        """Item 22: BEFORE hooks default blocking=True; an error must propagate.

        The same hook registered with blocking=False must NOT propagate.
        """
        # Default (blocking=True) BEFORE hook: error must propagate.
        hook_bll(BaseManagerForTest.create, timing=HookTiming.BEFORE, priority=10)(
            error_hook
        )
        with pytest.raises(ValueError):
            self.base_manager.create(name="Error Test")
        assert "error_hook" in hook_tracker.calls

        # Reset registry so we can re-register with blocking=False.
        BaseManagerForTest._hook_registry.clear()
        hook_tracker.calls.clear()
        # Re-register with blocking=False -- error must be swallowed.
        hook_bll(
            BaseManagerForTest.create,
            timing=HookTiming.BEFORE,
            priority=10,
            blocking=False,
        )(error_hook)
        entity = self.base_manager.create(name="Error Test 2")
        assert entity is not None
        assert entity.name == "Error Test 2"
        assert "error_hook" in hook_tracker.calls

    def test_create_operation(self):
        """Test creating an entity."""
        entity = self.base_manager.create(
            name="Test Entity", description="Test Description"
        )

        assert entity is not None
        assert entity.id is not None
        assert entity.name == "Test Entity"
        assert entity.description == "Test Description"
        assert entity.created_at is not None
        assert entity.created_by_user_id is not None

    def test_get_operation(self):
        """Test getting an entity by ID."""
        # First create an entity
        created_entity = self.base_manager.create(name="Get Test Entity")

        # Then get it
        entity = self.base_manager.get(id=created_entity.id)

        assert entity is not None
        assert entity.id == created_entity.id
        assert entity.name == "Get Test Entity"

    def test_list_operation(self):
        """Test listing entities."""
        # Create multiple entities
        entity1 = self.base_manager.create(name="List Test Entity 1")
        entity2 = self.base_manager.create(name="List Test Entity 2")

        # List all entities
        entities = self.base_manager.list()

        assert isinstance(entities, list)
        assert len(entities) >= 2

        # Check that our created entities are in the list
        entity_ids = [entity.id for entity in entities]
        assert entity1.id in entity_ids
        assert entity2.id in entity_ids

    def test_update_operation(self):
        """Test updating an entity."""
        # Create an entity first
        created_entity = self.base_manager.create(
            name="Update Test", description="Original"
        )

        # Update it
        updated = self.base_manager.update(
            id=created_entity.id,
            name="Updated Name",
            description="Updated Description",
        )

        assert updated is not None
        assert updated.id == created_entity.id
        assert updated.name == "Updated Name"
        assert updated.description == "Updated Description"

    def test_update_trusted_changes_a_field_the_update_schema_leaves_out(self):
        """A server-side update may change a field clients may not; the client's update drops it."""
        created = self.base_manager.create(name="Trusted", description="Original")
        # `count` is on the model but not in its Update schema: the client-facing update ignores it.
        dropped = self.base_manager.update(id=created.id, count=5)
        assert dropped.count is None
        updated = self.base_manager.update_trusted(
            id=created.id, count=5, description="Rewritten"
        )
        assert updated.id == created.id
        assert updated.count == 5
        assert updated.description == "Rewritten"
        # (Other tests' hooks on create may have renamed it; what matters is that it stayed.)
        assert updated.name == created.name
        assert self.base_manager.get(id=created.id).count == 5

    def test_update_trusted_validates_against_the_full_model(self):
        """A value the model refuses, or a name that is no field of it, is a 422, and nothing is written."""
        created = self.base_manager.create(name="Checked")
        with pytest.raises(HTTPException) as wrong_type:
            self.base_manager.update_trusted(id=created.id, count="many")
        assert wrong_type.value.status_code == 422
        with pytest.raises(HTTPException) as unknown:
            self.base_manager.update_trusted(id=created.id, colour="red")
        assert unknown.value.status_code == 422
        assert self.base_manager.get(id=created.id).count is None

    def test_update_trusted_runs_the_hooks_on_update(self):
        """Every before and after hook registered on update runs for a trusted update too."""
        seen: list[str] = []

        def before(context: HookContext) -> None:
            seen.append(f"before {context.method_name} {sorted(context.kwargs)}")

        def after(context: HookContext) -> None:
            seen.append(f"after {context.method_name}")

        hook_bll(BaseManagerForTest.update, timing=HookTiming.BEFORE, priority=90)(
            before
        )
        hook_bll(BaseManagerForTest.update, timing=HookTiming.AFTER, priority=90)(after)
        created = self.base_manager.create(name="Hooked")
        seen.clear()
        updated = self.base_manager.update_trusted(id=created.id, count=7)
        assert updated.count == 7
        assert [entry for entry in seen if entry.startswith("before update")]
        assert "after update" in seen

    def test_a_plain_update_inside_a_trusted_one_keeps_the_update_schema(self):
        """The trust is for update_trusted's own call only: a plain update made while it runs (here by
        a hook, on another record) still drops fields the Update schema leaves out."""
        other = self.base_manager.create(name="Bystander")
        nested: list[Any] = []

        def plain_update_meanwhile(context: HookContext) -> None:
            if not nested and context.kwargs.get("count") == 11:
                nested.append(self.base_manager.update(id=other.id, count=99))

        hook_bll(BaseManagerForTest.update, timing=HookTiming.BEFORE, priority=95)(
            plain_update_meanwhile
        )
        target = self.base_manager.create(name="Trusted target")
        assert self.base_manager.update_trusted(id=target.id, count=11).count == 11
        assert nested and nested[0].count is None
        assert self.base_manager.get(id=other.id).count is None

    def test_a_plain_update_in_another_thread_keeps_the_update_schema(self):
        """A trusted update's context never reaches a concurrent request (a ContextVar, not state on the manager)."""
        import threading

        record = self.base_manager.create(name="Concurrent")
        seen: list[Any] = []

        def plain() -> None:
            seen.append(self.base_manager.update(id=record.id, count=42))

        def start_plain_meanwhile(context: HookContext) -> None:
            if not seen and context.kwargs.get("count") == 12:
                worker = threading.Thread(target=plain)
                worker.start()
                worker.join()

        hook_bll(BaseManagerForTest.update, timing=HookTiming.BEFORE, priority=96)(
            start_plain_meanwhile
        )
        other = self.base_manager.create(name="Trusted elsewhere")
        self.base_manager.update_trusted(id=other.id, count=12)
        assert seen and seen[0].count is None

    def test_update_trusted_is_never_a_route(self):
        """RouterMixin's routes call update; nothing routes to update_trusted."""
        import inspect

        from zephyrex.pydantic2.fastapi import routes

        assert "update_trusted" not in inspect.getsource(routes)

    def test_delete_operation(self):
        """A delete is a soft delete: the row stays, stamped with when and
        by whom, and a read no longer finds it (404)."""
        created_entity = self.base_manager.create(name="Delete Test")

        self.base_manager.delete(id=created_entity.id)

        with pytest.raises(HTTPException) as gone:
            self.base_manager.get(id=created_entity.id)
        assert gone.value.status_code == 404
        assert created_entity.id not in {
            row.id for row in self.base_manager.list(name="Delete Test")
        }
        (tombstone,) = self.base_manager.list(
            id=created_entity.id, include_deleted=True, return_type="db"
        )
        assert tombstone.deleted_at is not None
        assert tombstone.deleted_by_user_id == ROOT_ID

    def test_delete_of_an_unknown_id_is_404(self):
        with pytest.raises(HTTPException) as missing:
            self.base_manager.delete(id=str(uuid.uuid4()))
        assert missing.value.status_code == 404

    def test_search_operation(self):
        """Test searching entities with various filters."""
        for i in range(3):
            self.base_manager.create(
                name=f"Search Test {i}", description=f"Description {i}"
            )
        # The substring 'Search Test' should match all three rows just created.
        results = self.base_manager.search(name={"inc": "Search Test"})
        assert isinstance(results, list)
        names = [r.name for r in results]
        assert {"Search Test 0", "Search Test 1", "Search Test 2"} <= set(
            names
        ), f"`inc` filter must match the seeded rows; got {names}"

    def test_search_string(self):
        # Seed an exact-match row alongside a near-match so `eq` is forced
        # to discriminate (older form just asserted ``isinstance(_, list)``,
        # which an unfiltered SELECT would also satisfy and silently let
        # broken filters through).
        self.base_manager.create(name="UniqueExactMatch", description="hit")
        self.base_manager.create(name="UniqueExactMatchExtra", description="miss")
        results = self.base_manager.search(name={"eq": "UniqueExactMatch"})
        assert isinstance(results, list)
        names = [r.name for r in results]
        assert names == [
            "UniqueExactMatch"
        ], f"`eq` filter must return exactly the matching row; got {names}"

    def test_search_numerical(self):
        results = self.base_manager.search(count={"gt": 3})
        assert isinstance(results, list)
        # Every row in the result must satisfy the predicate.
        for row in results:
            assert (
                getattr(row, "count", 0) > 3
            ), f"`gt: 3` filter returned row with count={row.count}"

    def test_search_datetime(self):
        # Seed a row so both bounds have something to discriminate against
        # — the autouse fixture drops/recreates the table per test, so we
        # cannot rely on data from other tests in the same class.
        self.base_manager.create(name="DatetimeFilterRow", description="x")
        # An always-future bound and an always-past bound bracket every
        # row created during the test — verifying both operators
        # narrow the result set rather than collapsing to no-op.
        far_future = datetime.now() + timedelta(days=365)
        far_past = datetime.now() - timedelta(days=365)
        none_after_future = self.base_manager.search(created_at={"after": far_future})
        all_after_past = self.base_manager.search(created_at={"after": far_past})
        assert none_after_future == [], (
            "`after: <year-from-now>` must return no rows; "
            f"got {len(none_after_future)} — filter is a no-op."
        )
        assert len(all_after_past) >= 1, (
            "`after: <year-ago>` must return all rows; "
            f"got {len(all_after_past)} — filter is a no-op."
        )

    def test_a_bound_method_search_transformer_filters(self):
        """A transformer registered as a bound method, as every manager
        registers them, applies. It was compared (the manager against its own
        class, never equal) and dropped, so a key with no column of its own
        (``named``; RoleManager's ``is_system``) filtered nothing."""
        self.base_manager.create(name="TransformerKeep", description="t")
        self.base_manager.create(name="TransformerDrop", description="t")
        found = self.base_manager.search(named={"eq": "TransformerKeep"})
        assert [row.name for row in found] == ["TransformerKeep"]

    def test_search_transformers_are_each_manager_s_own(self):
        """One manager's transformers never reach another's: they were one
        class-level dict every manager shared."""

        class OtherManager(AbstractBLLManager):
            Model = AbstractDbBaseEntityTestModel

        other = OtherManager()
        assert "named" in self.base_manager.search_transformers
        assert other.search_transformers == {}
        other.register_search_transformer("only_other", lambda value: [])
        assert "only_other" not in self.base_manager.search_transformers

    def _tagged_rows(self, count: int = 5):
        """``count`` rows sharing a fresh description tag, and the filter
        selecting them."""
        from zephyrex.logic.AbstractLogicManager import FieldComparison

        tag = uuid.uuid4().hex[:8]
        for index in range(count):
            self.base_manager.create(name=f"paged-{tag}-{index}", description=tag)
        return [
            FieldComparison(AbstractDbBaseEntityTestModel, "description", "eq", tag)
        ], tag

    def test_list_s_last_page_is_counted_with_its_filters(self):
        """page=-1 resolved against a count that ignored ``filters=``: with
        other rows in the table it landed past the end and returned nothing."""
        only_tagged, tag = self._tagged_rows()
        last = self.base_manager.list(
            filters=only_tagged, sort_by="name", page=-1, page_size=2
        )
        assert [row.name for row in last] == [f"paged-{tag}-4"]

    def test_search_pages_from_the_end_as_list_does(self):
        only_tagged, tag = self._tagged_rows()
        last = self.base_manager.search(
            filters=only_tagged, sort_by="name", page=-1, page_size=2
        )
        second_last = self.base_manager.search(
            filters=only_tagged, sort_by="name", page=-2, page_size=2
        )
        assert [row.name for row in last] == [f"paged-{tag}-4"]
        assert [row.name for row in second_last] == [
            f"paged-{tag}-2",
            f"paged-{tag}-3",
        ]

    def test_search_refuses_an_unknown_sort_field_as_list_does(self):
        """search ignored an unknown sort_by and returned rows in no order."""
        for query in (self.base_manager.list, self.base_manager.search):
            with pytest.raises(HTTPException) as refused:
                query(sort_by="no_such_field")
            assert refused.value.status_code == 422

    def test_search_and_list_return_the_same_rows(self):
        only_tagged, _ = self._tagged_rows(3)
        listed = self.base_manager.list(filters=only_tagged, sort_by="name")
        searched = self.base_manager.search(filters=only_tagged, sort_by="name")
        assert [row.id for row in listed] == [row.id for row in searched]
        assert type(listed[0]) is type(searched[0])

    @pytest.mark.parametrize(
        "operator, value",
        [
            ("contains", "50%_o"),
            ("contains", "%"),
            ("contains", "_"),
            ("startswith", "esc-50%_"),
            ("endswith", "%_off"),
        ],
    )
    def test_comparison_patterns_take_percent_and_underscore_literally(
        self, operator, value
    ):
        """A client's ``%`` and ``_`` in contains/startswith/endswith match
        only themselves, as like/ilike's already did; they were LIKE
        wildcards, so ``50%_o`` matched every ``50...o`` name."""
        from zephyrex.logic.AbstractLogicManager import FieldComparison

        tag = uuid.uuid4().hex[:6]
        for name in ("esc-50%_off", "esc-50Xoff", "esc-50 off"):
            self.base_manager.create(name=f"{name}", description=tag)
        found = self.base_manager.search(
            filters=[
                FieldComparison(
                    AbstractDbBaseEntityTestModel, "description", "eq", tag
                ),
                FieldComparison(AbstractDbBaseEntityTestModel, "name", operator, value),
            ]
        )
        assert [row.name for row in found] == ["esc-50%_off"]

    def test_search_filter_building(self):
        """Multiple field operators are ANDed and applied correctly to real rows.

        The old test mocked the ORM field so ``ilike`` returned a constant and
        asserted only ``len(filters) == 5`` -- a regression emitting the wrong
        operator (``eq`` for ``inc``, ``<`` for ``>``) still produced 5 filter
        objects and passed. Here we build the filters via ``search`` against real
        rows and assert only the row matching EVERY predicate survives, plus that
        a registered custom transformer is actually invoked.
        """
        # Seed rows so exactly one satisfies BOTH the name and description
        # substring predicates.
        self.base_manager.create(name="alpha", description="keep")  # matches both
        self.base_manager.create(name="alpha", description="drop")  # name only
        self.base_manager.create(name="omega", description="keep")  # description only

        # Prove the custom-transformer registration path is exercised (not a
        # no-op) by wrapping the real description transformer.
        transformer_calls: List[Any] = []
        real_description = self.base_manager.search_transformers["description"]

        def counting_description(value: Any) -> Any:
            transformer_calls.append(value)
            return real_description(value)

        self.base_manager.search_transformers["description"] = counting_description
        try:
            results = self.base_manager.search(
                name={"inc": "alpha"}, description={"inc": "keep"}
            )
        finally:
            self.base_manager.search_transformers["description"] = real_description

        pairs = sorted((r.name, r.description) for r in results)
        # Only the ("alpha", "keep") row matches BOTH substrings; a wrong
        # operator (eq vs inc) or an OR instead of an AND would change this set.
        assert pairs == [("alpha", "keep")], pairs
        assert transformer_calls == [{"inc": "keep"}], transformer_calls

    def test_get_field_types_memoizes_type_hints_per_class(self):
        """``get_field_types`` must categorize identically while resolving the
        applied model's type hints only once, no matter how many times list /
        search / count call it (was recomputed on every call)."""
        import zephyrex.logic.AbstractLogicManager.manager as manager_mod

        # Reference categorization computed against a cold cache with the real
        # ``get_type_hints`` — this is the exact pre-optimization output.
        manager_mod._type_hints_cache.clear()
        reference = self.base_manager.get_field_types()

        # Cold cache again, then count real resolutions across repeated calls.
        manager_mod._type_hints_cache.clear()
        with patch.object(
            manager_mod, "get_type_hints", wraps=manager_mod.get_type_hints
        ) as spy:
            first = self.base_manager.get_field_types()
            second = self.base_manager.get_field_types()
            # ``build_search_filters`` is the hot caller — it invokes
            # ``get_field_types`` on every search/list/count.
            self.base_manager.build_search_filters({})
            third = self.base_manager.get_field_types()

        # (a) Output/categorization is byte-for-byte unchanged across calls.
        assert first == reference
        assert second == reference
        assert third == reference

        # Sanity-check the categorization itself so the equality above is not
        # comparing two identically-broken results.
        string_fields, numeric_fields, date_fields, _boolean_fields = reference
        assert "name" in string_fields
        assert "description" in string_fields
        assert "count" in numeric_fields
        assert "created_at" in date_fields

        # (b) One resolution total for the class — down from once per call.
        assert spy.call_count == 1, (
            "get_type_hints must resolve the applied model once across repeated "
            f"get_field_types/build_search_filters calls; got {spy.call_count}"
        )

    def test_resolve_load_only_columns_adds_required_fields(self):
        """Required audit columns should always be included for load_only selections."""

        class DummyAttr:
            def __init__(self, key):
                self.key = key

        dummy_db = type("DummyDB", (), {})()
        dummy_db.__name__ = "DummyDB"
        dummy_db.id = DummyAttr("id")
        dummy_db.name = DummyAttr("name")
        dummy_db.created_at = DummyAttr("created_at")
        dummy_db.created_by_user_id = DummyAttr("created_by_user_id")
        dummy_db.updated_at = DummyAttr("updated_at")
        dummy_db.updated_by_user_id = DummyAttr("updated_by_user_id")
        dummy_db.__mapper__ = type(
            "DummyMapper",
            (),
            {
                "attrs": {
                    "id": None,
                    "name": None,
                    "created_at": None,
                    "created_by_user_id": None,
                    "updated_at": None,
                    "updated_by_user_id": None,
                }
            },
        )()

        with patch.object(
            BaseManagerForTest, "DB", new_callable=PropertyMock
        ) as db_prop:
            db_prop.return_value = dummy_db
            columns = self.base_manager._resolve_load_only_columns(["name"])

        keys = {getattr(column, "key", None) for column in columns}
        assert {
            "name",
            "id",
            "created_at",
            "created_by_user_id",
            "updated_at",
            "updated_by_user_id",
        } <= keys

    def test_resolve_load_only_columns_invalid_field(self):
        """Invalid fields should raise a ValueError with clear messaging."""

        class DummyAttr:
            def __init__(self, key):
                self.key = key

        dummy_db = type("DummyDB", (), {})()
        dummy_db.__name__ = "DummyDB"
        dummy_db.id = DummyAttr("id")
        dummy_db.__mapper__ = type("DummyMapper", (), {"attrs": {"id": None}})()

        with patch.object(
            BaseManagerForTest, "DB", new_callable=PropertyMock
        ) as db_prop:
            db_prop.return_value = dummy_db
            with pytest.raises(
                ValueError, match="Invalid fields for DummyDB: invalid_field"
            ):
                self.base_manager._resolve_load_only_columns(["invalid_field"])

    def test_resolve_load_only_columns_includes_required_model_fields(self):
        """Required Pydantic model fields should remain in load_only selections."""

        class DummyModel(BaseModel):
            name: str
            optional: Optional[str] = None

        class DummyAttr:
            def __init__(self, key):
                self.key = key

        dummy_db = type("DummyDB", (), {})()
        dummy_db.__name__ = "DummyDB"
        for attr_name in [
            "id",
            "name",
            "optional",
            "created_at",
            "created_by_user_id",
            "updated_at",
            "updated_by_user_id",
        ]:
            setattr(dummy_db, attr_name, DummyAttr(attr_name))
        dummy_db.__mapper__ = type(
            "DummyMapper",
            (),
            {
                "attrs": {
                    "id": None,
                    "name": None,
                    "optional": None,
                    "created_at": None,
                    "created_by_user_id": None,
                    "updated_at": None,
                    "updated_by_user_id": None,
                }
            },
        )()

        with (
            patch.object(
                BaseManagerForTest, "DB", new_callable=PropertyMock
            ) as db_prop,
            patch.object(BaseManagerForTest, "Model", DummyModel),
        ):
            db_prop.return_value = dummy_db
            columns = self.base_manager._resolve_load_only_columns(["optional"])

        keys = {getattr(column, "key", None) for column in columns}
        assert "name" in keys  # required field from model
        assert {
            "id",
            "created_at",
            "created_by_user_id",
            "updated_at",
            "updated_by_user_id",
        }.issubset(keys)

    def test_batch_update_operation(self):
        """Test batch updating entities."""
        # First create entities to update
        entity1 = self.base_manager.create(
            name="Original 1", description="Original Description 1"
        )
        entity2 = self.base_manager.create(
            name="Original 2", description="Original Description 2"
        )

        items = [
            {
                "id": entity1.id,
                "data": {"name": "Updated 1", "description": "Batch Update 1"},
            },
            {
                "id": entity2.id,
                "data": {"name": "Updated 2", "description": "Batch Update 2"},
            },
        ]

        results = self.base_manager.batch_update(items)

        assert len(results) == 2
        assert results[0].name == "Updated 1"
        assert results[1].name == "Updated 2"

    def test_batch_delete_operation(self):
        """Test batch deleting entities."""
        # First create entities to delete
        entity1 = self.base_manager.create(name="To Delete 1")
        entity2 = self.base_manager.create(name="To Delete 2")
        entity3 = self.base_manager.create(name="To Delete 3")

        ids = [entity1.id, entity2.id, entity3.id]

        # Mock the delete method to track calls
        original_delete = self.base_manager.delete
        delete_calls = []

        def mock_delete(id):
            delete_calls.append(id)
            return original_delete(id)

        self.base_manager.delete = mock_delete

        # Execute batch delete
        self.base_manager.batch_delete(ids)

        # Verify all IDs were deleted
        assert len(delete_calls) == 3
        for id in ids:
            assert id in delete_calls

        # Restore original method
        self.base_manager.delete = original_delete

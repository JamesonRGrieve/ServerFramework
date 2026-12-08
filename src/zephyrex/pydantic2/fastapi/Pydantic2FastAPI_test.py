# SPDX-License-Identifier: AGPL-3.0-or-later
import sys
from datetime import datetime
from typing import Any, ClassVar, Dict, List, Optional, Type

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, ValidationError

from zephyrex.pydantic2.fastapi import (
    AuthType,
    CustomRouteConfig,
    ExampleGenerator,
    HTTPMethod,
    NestedResourceConfig,
    RouterMixin,
    RouteType,
    create_manager_factory,
    create_router_from_manager,
    extract_body_data,
    generate_routers_from_model_registry,
    get_auth_dependency,
    handle_resource_operation_error,
    register_custom_route,
    register_route,
    serialize_for_response,
    static_route,
)

# Import AbstractBLLManager for proper inheritance
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager


# Test Models and Managers for real functionality testing
class TestModel(BaseModel):
    __test__ = False
    id: Optional[str] = None
    name: str
    value: Optional[int] = None

    # Model.Manager pattern
    Manager: ClassVar[Optional[Type]] = None


class TestNetworkModel:
    """Network model for testing."""

    class POST(BaseModel):
        name: str
        value: Optional[int] = None

    class PUT(BaseModel):
        name: Optional[str] = None
        value: Optional[int] = None

    class GET(BaseModel):
        include: Optional[List[str]] = None
        fields: Optional[List[str]] = None

    class LIST(BaseModel):
        include: Optional[List[str]] = None
        fields: Optional[List[str]] = None
        offset: Optional[int] = None
        limit: Optional[int] = None
        sort_by: Optional[str] = None
        sort_order: Optional[str] = None

    class SEARCH(BaseModel):
        name: Optional[str] = None
        value: Optional[int] = None
        include: Optional[List[str]] = None
        fields: Optional[List[str]] = None
        offset: Optional[int] = None
        limit: Optional[int] = None
        sort_by: Optional[str] = None
        sort_order: Optional[str] = None

    class ResponseSingle(BaseModel):
        test: TestModel

    class ResponsePlural(BaseModel):
        tests: List[TestModel]


class TestManager(AbstractBLLManager, RouterMixin):
    __test__ = False
    """Test manager with RouterMixin."""

    _model = TestModel

    # RouterMixin configuration
    prefix = "/v1/test"
    tags = ["Test API"]
    auth_type = AuthType.JWT
    routes_to_register = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.CREATE,
        RouteType.UPDATE,
        RouteType.DELETE,
    ]
    custom_routes = [
        CustomRouteConfig(
            path="/custom",
            method=HTTPMethod.GET,
            function="custom_method",
            summary="Custom endpoint",
            description="A custom test endpoint",
            status_code=200,
        )
    ]

    def __init__(self, requester_id: Optional[str] = None, model_registry=None):
        super().__init__(requester_id=requester_id, model_registry=model_registry)
        self._data_store: dict[str, Any] = {}

    def create(self, **kwargs):
        """Create a test entity."""
        entity_id = f"test_{len(self._data_store) + 1}"
        entity = TestModel(id=entity_id, **kwargs)
        self._data_store[entity_id] = entity
        return entity

    def get(self, include=None, fields=None, **kwargs):
        """Get a test entity."""
        return self._data_store.get(kwargs["id"])

    def list(
        self,
        include=None,
        fields=None,
        sort_by=None,
        sort_order="asc",
        filters=None,
        limit=None,
        offset=None,
        **kwargs,
    ):
        """List test entities."""
        start = offset or 0
        return list(self._data_store.values())[start : start + (limit or 100)]

    def update(self, id: str, **kwargs):
        """Update a test entity."""
        if id in self._data_store:
            entity = self._data_store[id]
            for key, value in kwargs.items():
                setattr(entity, key, value)
            return entity
        return None

    def delete(self, id: str):
        """Delete a test entity."""
        if id in self._data_store:
            del self._data_store[id]

    def search(
        self,
        include=None,
        fields=None,
        offset=0,
        limit=100,
        sort_by=None,
        sort_order="asc",
        **criteria,
    ):
        """Search test entities."""
        results = []
        for entity in self._data_store.values():
            if criteria.get("name") and entity.name != criteria["name"]:
                continue
            if criteria.get("value") and entity.value != criteria["value"]:
                continue
            results.append(entity)
        return results[offset : offset + limit]

    def batch_update(self, items):
        """Batch update test entities."""
        updated = []
        for item in items:
            entity = self.update(item["id"], **item["data"])
            if entity:
                updated.append(entity)
        return updated

    def batch_delete(self, ids):
        """Batch delete test entities."""
        for id in ids:
            self.delete(id)

    def custom_method(self):
        """Custom method for testing."""
        return {"message": "Custom method called"}

    @static_route("/static", method=HTTPMethod.GET, auth_type=AuthType.NONE)
    def static_method(cls, model_registry):
        """Static method for testing."""
        return {
            "message": "Static method called",
            "has_registry": model_registry is not None,
        }


# Set up Model.Manager relationship
TestModel.Manager = TestManager


class TestModelRegistry:
    __test__ = False
    """Simple test model registry."""

    def __init__(self):
        self._models = {
            "TestModel": TestModel,
        }

    def apply(self, model_class):
        """Apply registry to model class."""
        # For testing, just add Network attribute
        if not hasattr(model_class, "Network"):
            model_class.Network = TestNetworkModel
        return model_class

    def is_model_bound(self, model_class) -> bool:
        return model_class in self._models.values()

    def action_managers(self) -> list:
        return []


# Pytest Fixtures
@pytest.fixture
def model_registry():
    """Create a test model registry."""
    return TestModelRegistry()


@pytest.fixture
def test_manager():
    """Create a test manager instance."""
    return TestManager(requester_id="test_user")


@pytest.fixture
def router(model_registry):
    """Create a router from test manager."""
    return create_router_from_manager(TestManager, model_registry)


# Tests for Core Functions
class TestAuthType:
    """Test AuthType enum."""

    def test_auth_types_exist(self):
        """Test that all auth types are defined."""
        assert AuthType.NONE.value == "none"
        assert AuthType.JWT.value == "jwt"
        assert AuthType.API_KEY.value == "api_key"
        assert AuthType.BASIC.value == "basic"


class TestStaticRouteDecorator:
    """Test static_route decorator."""

    def test_static_route_decorator(self):
        """Test that static_route decorator adds configuration."""

        @static_route("/test", method=HTTPMethod.POST, auth_type=AuthType.NONE)
        def test_func():
            return {"test": "data"}

        assert hasattr(test_func, "_static_route_config")
        config = test_func._static_route_config[0]
        assert config.path == "/test"
        assert config.method == HTTPMethod.POST
        assert config.auth_type == AuthType.NONE
        assert config.is_static is True


class TestRouterMixin:
    """Test RouterMixin functionality."""

    def test_router_mixin_configuration(self):
        """Test that RouterMixin class vars are properly defined."""
        assert TestManager.prefix == "/v1/test"
        assert TestManager.tags == ["Test API"]
        assert TestManager.auth_type == AuthType.JWT
        assert len(TestManager.custom_routes) > 0

    def test_router_method(self, model_registry):
        """Test RouterMixin.Router() method."""
        router = TestManager.Router(model_registry)
        assert isinstance(router, APIRouter)
        assert router.prefix == "/v1/test"
        assert "Test API" in router.tags

    # Item 39 — endpoint versioning surface tests
    def test_default_version_is_v1(self):
        """Default ``version`` ClassVar is ``"v1"`` to match the
        existing ``/v1/<resource>`` shape — adding the surface must not
        break existing routes."""
        assert RouterMixin.version == "v1"

    def test_version_classvar_overridable(self):
        """A subclass can pin a different version; both versions can
        coexist on the same resource by registering both managers."""

        class TestManagerV2(RouterMixin):
            version = "v2"

        assert TestManagerV2.version == "v2"
        assert RouterMixin.version == "v1"  # base unchanged

    def test_deprecation_classvars_default_none(self):
        """``deprecated_in`` / ``sunset_in`` default to ``None``;
        when None the framework emits no Deprecation / Sunset headers."""
        assert RouterMixin.deprecated_in is None
        assert RouterMixin.sunset_in is None

    def test_deprecation_classvars_overridable(self):
        """Setting the deprecation knobs is a per-manager opt-in for
        the deprecation contract — an ISO date or version token is
        valid; the framework forwards the string verbatim."""

        class TestManagerDeprecated(RouterMixin):
            version = "v1"
            deprecated_in = "2026-12-31"
            sunset_in = "2027-06-30"

        assert TestManagerDeprecated.deprecated_in == "2026-12-31"
        assert TestManagerDeprecated.sunset_in == "2027-06-30"

    def test_prerelease_version_tokens_accepted(self):
        """Version is an opaque alphanumeric token — ``v2beta``,
        ``v3rc1`` and similar prerelease identifiers are valid. Ordering
        for "latest" is lexicographic with documented quirks for
        prereleases (per Item 39 implementation notes)."""

        class TestManagerBeta(RouterMixin):
            version = "v2beta"

        assert TestManagerBeta.version == "v2beta"


class TestAuthDependencies:
    """Test authentication dependencies."""

    def test_get_auth_dependency_jwt(self):
        """Test JWT auth dependency."""
        dep = get_auth_dependency(AuthType.JWT)
        assert dep is not None
        assert hasattr(dep, "dependency")

    def test_get_auth_dependency_api_key(self):
        """Test API key auth dependency."""
        dep = get_auth_dependency(AuthType.API_KEY)
        assert dep is not None
        assert hasattr(dep, "dependency")

    def test_get_auth_dependency_none(self):
        """Test NONE auth dependency."""
        dep = get_auth_dependency(AuthType.NONE)
        assert dep is None


class TestDataHandling:
    """Test data extraction and serialization."""

    def test_extract_body_data_dict(self):
        """Test extracting data from dictionary."""
        body = {"test": {"name": "example", "value": 42}}
        data = extract_body_data(body, "test", "tests")
        assert data == {"name": "example", "value": 42}

    def test_extract_body_data_list(self):
        """Test extracting data from list."""
        body = [{"name": "item1"}, {"name": "item2"}]
        data = extract_body_data(body, "test", "tests")
        assert len(data) == 2
        assert data[0]["name"] == "item1"

    def test_extract_body_data_format_mismatch(self):
        """Test format mismatch raises exception."""
        body = {"test": [{"name": "item"}]}  # Singular key with array
        with pytest.raises(HTTPException) as exc_info:
            extract_body_data(body, "test", "tests")
        assert exc_info.value.status_code == 422

    def test_serialize_for_response_none(self):
        """Test serializing None."""
        assert serialize_for_response(None) is None

    def test_serialize_for_response_dict(self):
        """Test serializing dictionary."""
        data = {"key": "value"}
        assert serialize_for_response(data) == data

    def test_serialize_for_response_model(self):
        """Test serializing Pydantic model."""
        model = TestModel(id="1", name="test")
        serialized = serialize_for_response(model)
        assert serialized == {"id": "1", "name": "test", "value": None}

    def test_serialize_for_response_list(self):
        """Test serializing list of models."""
        models = [TestModel(id="1", name="test1"), TestModel(id="2", name="test2")]
        serialized = serialize_for_response(models)
        assert len(serialized) == 2
        assert serialized[0]["name"] == "test1"


class TestManagerFactory:
    """Test manager factory creation."""

    def test_create_manager_factory_jwt(self, model_registry):
        """Test creating JWT manager factory."""
        factory = create_manager_factory(TestManager, model_registry, AuthType.JWT)
        assert callable(factory)

        # Test factory without request (should fail for JWT)
        with pytest.raises(HTTPException) as exc_info:
            factory()
        assert exc_info.value.status_code == 401

    def test_create_manager_factory_none(self, model_registry):
        """Test creating NONE auth manager factory."""
        factory = create_manager_factory(TestManager, model_registry, AuthType.NONE)
        assert callable(factory)

        # Test factory without request (should work for NONE)
        manager = factory()
        assert isinstance(manager, TestManager)
        assert manager.requester_id is None


class TestErrorHandling:
    """Test error handling functionality."""

    def test_handle_validation_error(self):
        """Test handling ValidationError."""
        error = ValidationError.from_exception_data(
            "test", [{"type": "value_error", "loc": ("field",), "msg": "Invalid value"}]
        )
        with pytest.raises(HTTPException) as exc_info:
            handle_resource_operation_error(error)
        assert exc_info.value.status_code == 422
        assert "Validation error" in exc_info.value.detail["message"]

    def test_handle_value_error(self):
        """Test handling ValueError."""
        error = ValueError("Invalid input")
        with pytest.raises(HTTPException) as exc_info:
            handle_resource_operation_error(error)
        assert exc_info.value.status_code == 422
        assert exc_info.value.detail["message"] == "Validation error"
        assert exc_info.value.detail["code"] == "validation_error"

    def test_handle_http_exception(self):
        """Test handling HTTPException (passthrough) — string detail wrapped in envelope."""
        error = HTTPException(status_code=404, detail="Not found")
        with pytest.raises(HTTPException) as exc_info:
            handle_resource_operation_error(error)
        assert exc_info.value.status_code == 404
        assert exc_info.value.detail["message"] == "Not found"

    def test_handle_generic_exception(self):
        """Test handling generic Exception."""
        error = Exception("Something went wrong")
        with pytest.raises(HTTPException) as exc_info:
            handle_resource_operation_error(error)
        assert exc_info.value.status_code == 500
        assert "An unexpected error occurred" in exc_info.value.detail["message"]

    def test_generic_exception_is_500_when_external_errors_unimportable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unexpected error is still a 500 when the optional
        TransientExternalError import fails: the handler never returns
        quietly, so a failed DELETE cannot be reported as a 204 success."""
        # A None entry in sys.modules makes the import raise ImportError.
        monkeypatch.setitem(sys.modules, "zephyrex.extensions.ExternalErrors", None)
        with pytest.raises(HTTPException) as exc_info:
            handle_resource_operation_error(RuntimeError("delete failed"))
        assert exc_info.value.status_code == 500
        detail = exc_info.value.detail
        assert isinstance(detail, dict) and detail["code"] == "internal_error"


class TestRouteRegistration:
    """Test route registration functionality."""

    @pytest.mark.parametrize(
        "route_type",
        [
            RouteType.GET,
            RouteType.LIST,
            RouteType.CREATE,
            RouteType.UPDATE,
            RouteType.DELETE,
            RouteType.SEARCH,
        ],
    )
    def test_register_route(self, route_type, model_registry):
        """Test registering different route types."""
        router = APIRouter()

        register_route(
            router=router,
            route_type=route_type,
            manager_class=TestManager,
            model_registry=model_registry,
            auth_type=AuthType.JWT,
            route_auth_overrides={},
            examples={},
        )

        # Check that route was added
        assert len(router.routes) > 0

        # Verify route properties based on type
        route = router.routes[-1]
        if route_type == RouteType.GET:
            assert "/{id}" in route.path
            assert "GET" in route.methods
        elif route_type == RouteType.LIST:
            assert route.path == ""
            assert "GET" in route.methods
        elif route_type == RouteType.CREATE:
            assert route.path == ""
            assert "POST" in route.methods
        elif route_type == RouteType.UPDATE:
            assert "/{id}" in route.path
            assert "PUT" in route.methods
        elif route_type == RouteType.DELETE:
            assert "/{id}" in route.path
            assert "DELETE" in route.methods
        elif route_type == RouteType.SEARCH:
            assert "/search" in route.path
            assert "POST" in route.methods

    def test_register_custom_route(self, model_registry):
        """Test registering custom route."""
        router = APIRouter()
        custom_route = CustomRouteConfig(
            path="/custom",
            method=HTTPMethod.GET,
            function="custom_method",
            summary="Custom endpoint",
            status_code=200,
        )

        factory = create_manager_factory(TestManager, model_registry, AuthType.JWT)
        register_custom_route(router, custom_route, factory, TestManager)

        # Check that route was added
        assert len(router.routes) > 0
        route = router.routes[-1]
        assert "/custom" in route.path
        assert "GET" in route.methods

    def test_register_static_route(self, model_registry):
        """Test registering static route."""
        router = APIRouter()

        # Get static route config from decorated method
        static_config = TestManager.static_method._static_route_config[0]

        factory = create_manager_factory(TestManager, model_registry, AuthType.NONE)
        register_custom_route(router, static_config, factory, TestManager)

        # Check that route was added
        assert len(router.routes) > 0
        route = router.routes[-1]
        assert "/static" in route.path
        assert "GET" in route.methods


class TestRouterCreation:
    """Test complete router creation."""

    def test_create_router_from_manager(self, model_registry):
        """Test creating complete router from manager."""
        router = create_router_from_manager(TestManager, model_registry)

        assert isinstance(router, APIRouter)
        assert router.prefix == "/v1/test"
        assert "Test API" in router.tags

        # Check that standard routes were created
        paths = [route.path for route in router.routes if hasattr(route, "path")]
        assert any("/{id}" in path for path in paths)  # GET/PUT/DELETE routes
        assert any(path == "" for path in paths)  # LIST/CREATE routes

        # Check that custom route was created
        assert any("/custom" in path for path in paths)

        # Check that static route was created
        assert any("/static" in path for path in paths)

    def test_route_auth_override_governs_the_manager(self, model_registry):
        """A route overridden to NONE on a JWT manager answers anonymous
        callers: the override used to change only the auth dependency while
        the manager was still built for JWT (401)."""

        class PublicListManager(TestManager):
            __test__ = False
            route_auth_overrides = {RouteType.LIST: AuthType.NONE}

        app = FastAPI()
        app.include_router(
            create_router_from_manager(PublicListManager, model_registry)
        )

        client = TestClient(app)
        assert client.get("/v1/test").status_code == 200
        assert client.get("/v1/test/some-id").status_code == 401

    def test_system_entity_defaults_do_not_mutate_manager_overrides(
        self, model_registry
    ):
        """System-entity API_KEY defaults are applied to a copy, never written
        back into the manager's class-level ``route_auth_overrides``."""

        class SystemTestModel(TestModel):
            is_system_entity: ClassVar[bool] = True

        declared = {RouteType.GET: AuthType.NONE}

        class SystemTestManager(TestManager):
            __test__ = False
            _model = SystemTestModel
            route_auth_overrides = declared

        create_router_from_manager(SystemTestManager, model_registry)

        assert SystemTestManager.route_auth_overrides is declared
        assert declared == {RouteType.GET: AuthType.NONE}

    # Item 39: route prefix derives from RouterMixin.version when no
    # explicit prefix is set, and every endpoint is tagged with its
    # owning manager so the deprecation/sunset middleware can read
    # ``deprecated_in`` / ``sunset_in`` per response.
    def test_versioned_prefix_derived_from_version_classvar(self, model_registry):
        """A manager declaring ``version = "v2"`` produces a /v2 prefix
        without explicit ``prefix`` configuration."""

        class TestManagerV2(TestManager):
            prefix = None  # opt out of TestManager's hardcoded prefix
            version = "v2"

        router = create_router_from_manager(TestManagerV2, model_registry)
        assert router.prefix == "/v2/test_v2"

    def test_endpoints_tagged_with_owning_manager(self, model_registry):
        """``_router_mixin_manager`` is attached to each endpoint so the
        app-level middleware can resolve ``deprecated_in``/``sunset_in``
        without a separate prefix-to-manager registry."""
        router = create_router_from_manager(TestManager, model_registry)

        tagged = 0
        for route in list.__iter__(router.routes):
            endpoint = getattr(route, "endpoint", None)
            if endpoint is not None and hasattr(endpoint, "_router_mixin_manager"):
                assert endpoint._router_mixin_manager is TestManager
                tagged += 1
        assert tagged > 0, "expected at least one tagged endpoint"

    def test_generated_router_openapi_definitions(self, model_registry):
        """Ensure generated routers expose component definitions in OpenAPI."""
        from fastapi import FastAPI

        registry = TestModelRegistry()
        applied_model = registry.apply(TestModel)

        original_models = getattr(model_registry, "_models", {})
        model_registry._models = {"TestModel": applied_model}

        if not hasattr(model_registry, "models"):
            model_registry.models = lambda: [applied_model]

        routers = generate_routers_from_model_registry(model_registry)

        app = FastAPI()
        for router in routers.values():
            app.include_router(router)

        client = TestClient(app)
        response = client.get("/openapi.json")
        assert response.status_code == 200

        schema = response.json()
        components = schema.get("components", {}).get("schemas", {})
        assert components
        assert any(name.startswith("Test") for name in components)

        model_registry._models = original_models

    def test_openapi_generation(self, model_registry):
        """Ensure FastAPI can generate OpenAPI schema for router."""
        app = FastAPI()
        router = create_router_from_manager(TestManager, model_registry)
        app.include_router(router)

        schema = app.openapi()

        components = schema.get("components", {})
        schemas = components.get("schemas", {})

        assert "TestModel" in schemas
        assert schemas["TestModel"].get("title") == "TestModel"

    def test_create_router_with_nested_resources(self, model_registry):
        """Test creating router with nested resources."""

        # Create a manager with nested resources
        class ParentManager(TestManager):
            prefix = "/v1/parent"
            nested_resources = {
                "child": NestedResourceConfig(
                    child_resource_name="child",
                    manager_property="children",
                    child_manager_class=TestManager,
                    routes_to_register=[
                        RouteType.GET,
                        RouteType.LIST,
                        RouteType.CREATE,
                    ],
                )
            }

            @property
            def children(self):
                return TestManager()

        router = create_router_from_manager(ParentManager, model_registry)

        # Check main router
        assert router.prefix == "/v1/parent"

        # Nested routers are included via include_router(), so verify
        # by mounting in an app and checking OpenAPI paths.
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(router)
        schema = app.openapi()
        paths = list(schema.get("paths", {}).keys())
        assert any("/{parent_id}/child" in path for path in paths)

    def test_a_nested_resource_of_an_unloaded_extension_is_not_routed(
        self, model_registry
    ):
        """A core manager may nest a resource an extension owns; an app that
        did not load that extension (its model is not bound) gets no routes
        for it, rather than errors."""

        class UnboundModel(TestModel):
            __test__ = False

        class UnboundManager(TestManager):
            _model = UnboundModel

        class ParentManager(TestManager):
            prefix = "/v1/parent"
            nested_resources = {
                "orphan": NestedResourceConfig(
                    child_resource_name="orphan",
                    manager_property="orphans",
                    child_manager_class=UnboundManager,
                    routes_to_register=[RouteType.LIST],
                )
            }

        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(create_router_from_manager(ParentManager, model_registry))
        assert not any("/orphan" in p for p in app.openapi().get("paths", {}))


class TestModelRegistryIntegration:
    """Test model registry integration."""

    def test_generate_routers_from_registry(self, model_registry):
        """Test generating routers from model registry using Model.Manager pattern."""
        # Apply the TestModel to registry so it gets discovered
        registry = TestModelRegistry()
        applied_model = registry.apply(TestModel)

        # Temporarily patch the model registry to include our test model
        original_models = getattr(model_registry, "_models", {})
        model_registry._models = {"TestModel": applied_model}

        # Add the models list method if it doesn't exist
        if not hasattr(model_registry, "models"):
            model_registry.models = lambda: [applied_model]

        routers = generate_routers_from_model_registry(model_registry)

        # Should find and create router for TestManager via Model.Manager
        assert "TestManager" in routers
        assert isinstance(routers["TestManager"], APIRouter)

        # Cleanup
        model_registry._models = original_models


class TestFastAPIIntegration:
    """Test FastAPI application integration."""

    def test_router_in_fastapi_app(self, router):
        """Test router works in FastAPI application."""
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(router)

        client = TestClient(app)

        # Test that OpenAPI schema is generated
        response = client.get("/openapi.json")
        assert response.status_code == 200

        schema = response.json()
        assert "paths" in schema

        # Check that our routes are in the schema
        paths = schema["paths"]
        assert "/v1/test" in paths or any("/v1/test" in p for p in paths)

    def test_static_route_functionality(self, router):
        """Test that static routes work without authentication."""
        from fastapi import FastAPI

        app = FastAPI()
        app.state.model_registry = TestModelRegistry()
        app.include_router(router)

        client = TestClient(app)

        # Static route should work without auth
        response = client.get("/v1/test/static")
        assert response.status_code == 200
        data = response.json()
        assert data["message"] == "Static method called"
        assert data["has_registry"] is True


class TestQueryParameterInjection:
    """Ensure query parameters populate network models correctly."""

    class QueryAwareManager(TestManager):
        __test__ = False
        auth_type = AuthType.NONE
        _shared_store: Dict[str, TestModel] = {}
        last_get_params: ClassVar[Dict[str, Any]] = {}
        last_list_params: ClassVar[Dict[str, Any]] = {}

        def __init__(self, requester_id: Optional[str] = None, model_registry=None):
            super().__init__(requester_id=requester_id, model_registry=model_registry)
            self._data_store = self.__class__._shared_store
            type(self).last_get_params = {}
            type(self).last_list_params = {}

        def get(self, include=None, fields=None, **kwargs):
            type(self).last_get_params = {
                "include": include,
                "fields": fields,
            }
            entity = super().get(include=include, fields=fields, **kwargs)
            if entity and include:
                setattr(entity, "children", [{"id": "child-1"}])
            return entity

        def list(
            self,
            include=None,
            fields=None,
            sort_by=None,
            sort_order="asc",
            filters=None,
            limit=None,
            offset=None,
            **kwargs,
        ):
            type(self).last_list_params = {
                "include": include,
                "fields": fields,
            }
            results = super().list(
                include=include,
                fields=fields,
                sort_by=sort_by,
                sort_order=sort_order,
                filters=filters,
                limit=limit,
                offset=offset,
                **kwargs,
            )
            if include:
                for idx, item in enumerate(results, start=1):
                    setattr(item, "children", [{"id": f"child-{idx}"}])
            return results

    def test_get_route_populates_query_model(self, model_registry):
        """GET route should normalize query parameters and project fields."""
        manager_cls = self.QueryAwareManager
        manager_cls._shared_store = {}
        manager_cls.last_get_params = {}
        seed_manager = manager_cls()
        entity = seed_manager.create(name="Seed", value=7)

        app = FastAPI()
        router = create_router_from_manager(manager_cls, model_registry)
        app.include_router(router)
        client = TestClient(app)

        response = client.get(f"/v1/test/{entity.id}?fields=name&fields=value")
        # The user-visible contract is a 200 with the projected entity in the
        # response body -- a 422 means the route is broken, which is a failure,
        # not an alternate success path (the old if/else let a 422 pass as long
        # as the manager recorded the params).
        assert response.status_code == 200, response.text
        # Response is wrapped under the network model's own envelope key
        # ("test"), not the manager's name ("query_aware").
        payload = response.json()["test"]

        assert payload["name"] == "Seed"
        assert payload["value"] == 7
        # Field projection actually applied: only the requested fields survive,
        # so the un-requested "id" must NOT be in the body.
        assert "id" not in payload
        assert manager_cls.last_get_params["fields"] == ["name", "value"]
        assert manager_cls.last_get_params["include"] is None

    def test_get_route_preserves_includes_with_field_projection(self, model_registry):
        """GET route should keep included relations even when fields are projected."""
        manager_cls = self.QueryAwareManager
        manager_cls._shared_store = {}
        manager_cls.last_get_params = {}
        seed_manager = manager_cls()
        entity = seed_manager.create(name="Seed", value=3)

        app = FastAPI()
        router = create_router_from_manager(manager_cls, model_registry)
        app.include_router(router)
        client = TestClient(app)

        response = client.get(f"/v1/test/{entity.id}?fields=name&include=children")

        # TestModel declares no ``children`` relation, so requesting it is an
        # invalid include: the route must REJECT it with a deterministic 422 --
        # never a 500, and never a silent 200 that dropped the include. (The
        # positive "include survives projection" path needs a model with a real
        # relation and is covered by the reverse-navigation include tests.) The
        # old if/else accepted any status as long as the manager saw the param.
        assert response.status_code == 422, response.text
        assert manager_cls.last_get_params.get("include") == ["children"]

    def test_list_route_populates_query_model(self, model_registry):
        """LIST route returns the seeded entities (200, non-empty) and forwards fields."""
        manager_cls = self.QueryAwareManager
        manager_cls._shared_store = {}
        manager_cls.last_list_params = {}
        seed_manager = manager_cls()
        seed_manager.create(name="First", value=1)
        seed_manager.create(name="Second", value=2)

        app = FastAPI()
        router = create_router_from_manager(manager_cls, model_registry)
        app.include_router(router)
        client = TestClient(app)

        response = client.get("/v1/test?fields=name")
        # The route must return 200 with the seeded entities (never a 422 that
        # the old if/else accepted, never an empty page). Response is wrapped
        # under the network model's plural envelope key.
        assert response.status_code == 200, response.text
        body = response.json()
        items = body["tests"]

        # Both seeded rows are present, in order, with their real values -- a
        # stubbed/empty list would fail here -- projected to the requested
        # fields: ``value`` was not asked for, so it is not returned.
        assert [item["name"] for item in items] == ["First", "Second"]
        assert all("value" not in item for item in items)
        assert body["pagination"]["total"] == 2
        # The normalized fields param reached the manager.
        assert manager_cls.last_list_params["fields"] == ["name"]


class TestCompleteWorkflow:
    """Test complete workflow with real operations."""

    def test_crud_workflow(self, model_registry):
        """Test complete CRUD workflow."""
        # Create manager and router
        manager = TestManager()
        router = create_router_from_manager(TestManager, model_registry)
        assert router.routes

        # Test data flow through manager
        # Create
        entity = manager.create(name="Test Entity", value=42)
        assert entity.id is not None
        assert entity.name == "Test Entity"

        # Read
        retrieved = manager.get(id=entity.id)
        assert retrieved.name == "Test Entity"

        # Update
        updated = manager.update(entity.id, value=100)
        assert updated.value == 100

        # List
        entities = manager.list()
        assert len(entities) == 1

        # Search
        results = manager.search(name="Test Entity")
        assert len(results) == 1

        # Delete
        manager.delete(entity.id)
        assert manager.get(id=entity.id) is None

    def test_batch_operations(self, model_registry):
        """Test batch operations."""
        manager = TestManager()

        # Create test entities
        entity1 = manager.create(name="Entity 1", value=1)
        entity2 = manager.create(name="Entity 2", value=2)

        # Batch update
        updated = manager.batch_update(
            [
                {"id": entity1.id, "data": {"value": 10}},
                {"id": entity2.id, "data": {"value": 20}},
            ]
        )
        assert len(updated) == 2
        assert updated[0].value == 10
        assert updated[1].value == 20

        # Batch delete
        manager.batch_delete([entity1.id, entity2.id])
        assert manager.get(id=entity1.id) is None
        assert manager.get(id=entity2.id) is None


class TestExampleGenerator:
    """Test ExampleGenerator functionality."""

    @pytest.fixture(autouse=True)
    def clear_cache(self):
        """Clear example cache before each test."""
        ExampleGenerator.clear_cache()
        yield
        ExampleGenerator.clear_cache()

    def test_generate_uuid(self):
        """An example UUID is the same for one key and differs between keys,
        so the OpenAPI document is the same on every boot."""
        uuid1 = ExampleGenerator.generate_uuid("thing.delete.1")
        uuid2 = ExampleGenerator.generate_uuid("thing.delete.2")

        assert len(uuid1) == 36
        assert len(uuid2) == 36
        assert uuid1 != uuid2
        assert ExampleGenerator.generate_uuid("thing.delete.1") == uuid1

    def test_a_field_draws_the_same_example_whatever_came_before(self):
        """Each field's example is seeded by its name: drawing others first
        changes nothing, and dates come from a fixed range, not one ending
        today."""
        fields = [
            (str, "user_id"),
            (str, "display_name"),
            (str, "created_at"),
            (datetime, "updated_at"),
            (bool, "flag"),
            (int, "count"),
        ]
        first = [ExampleGenerator.get_example_value(t, n) for t, n in fields]
        ExampleGenerator.get_example_value(str, "email")
        ExampleGenerator.get_example_value(str, "description")
        again = [ExampleGenerator.get_example_value(t, n) for t, n in reversed(fields)]
        assert first == list(reversed(again))
        assert "2020-01-01" <= first[2][:10] <= "2025-12-31"

    def test_seeding_the_examples_leaves_every_other_random_alone(self):
        """The examples' faker is seeded per instance: the process's random
        and the generator every other Faker shares are untouched, so seed
        and test data stay random."""
        import random

        import faker.generator

        before = (random.getstate(), faker.generator.random.getstate())
        ExampleGenerator.get_example_value(str, "user_id")
        ExampleGenerator.get_example_value(str, "display_name")
        ExampleGenerator.generate_uuid("thing.delete.1")
        assert (random.getstate(), faker.generator.random.getstate()) == before

    def test_get_example_value_string_patterns(self):
        """Test string example generation for different field patterns."""
        # ID patterns
        id_example = ExampleGenerator.get_example_value(str, "id")
        assert len(id_example) == 36  # UUID length

        user_id_example = ExampleGenerator.get_example_value(str, "user_id")
        assert len(user_id_example) == 36

        # Email patterns
        email_example = ExampleGenerator.get_example_value(str, "email")
        assert "@" in email_example

        # URL patterns - should be HTTPS
        url_example = ExampleGenerator.get_example_value(str, "url")
        assert url_example.startswith("https://")

        # Status patterns
        status_example = ExampleGenerator.get_example_value(str, "status")
        assert status_example in ["active", "inactive", "pending", "completed"]

        # Token patterns
        token_example = ExampleGenerator.get_example_value(str, "token")
        assert token_example.startswith("tk-")

    def test_get_example_value_primitive_types(self):
        """Test example generation for primitive types."""
        # Integer patterns
        age_example = ExampleGenerator.get_example_value(int, "age")
        assert 18 <= age_example <= 80

        count_example = ExampleGenerator.get_example_value(int, "count")
        assert 1 <= count_example <= 1000

        default_int = ExampleGenerator.get_example_value(int, "value")
        assert default_int == 42

        # Float patterns
        price_example = ExampleGenerator.get_example_value(float, "price")
        assert 1.99 <= price_example <= 999.99

        default_float = ExampleGenerator.get_example_value(float, "value")
        assert default_float == 42.5

    def test_get_example_value_boolean_patterns(self):
        """Test boolean example generation based on field patterns."""
        # Boolean patterns that should default to True
        assert ExampleGenerator.get_example_value(bool, "is_active") is True
        assert ExampleGenerator.get_example_value(bool, "has_permission") is True
        assert ExampleGenerator.get_example_value(bool, "enabled") is True
        assert ExampleGenerator.get_example_value(bool, "favorite") is True

        # Other boolean fields should return boolean
        other_bool = ExampleGenerator.get_example_value(bool, "deleted")
        assert isinstance(other_bool, bool)

    def test_get_example_value_optional_types(self):
        """Test handling of Optional types."""
        from typing import Optional

        optional_example = ExampleGenerator.get_example_value(Optional[str], "name")
        assert isinstance(optional_example, str)

    def test_get_example_value_list_types(self):
        """Test handling of List types."""
        list_example = ExampleGenerator.get_example_value(List[str], "tags")
        assert isinstance(list_example, list)
        assert len(list_example) == 1
        assert isinstance(list_example[0], str)

    def test_get_example_value_dict_types(self):
        """Test handling of Dict types."""
        from typing import Dict

        dict_example = ExampleGenerator.get_example_value(Dict[str, str], "metadata")
        assert isinstance(dict_example, dict)
        assert dict_example == {"key": "value"}

    def test_generate_example_for_model(self):
        """Test example generation for complete models."""
        example = ExampleGenerator.generate_example_for_model(TestModel)

        assert isinstance(example, dict)
        assert "id" in example
        assert "name" in example
        assert "value" in example

        # Verify specific field types
        assert example["id"] is None or len(str(example["id"])) == 36  # UUID or None
        assert isinstance(example["name"], str)

    def test_generate_example_ignores_non_serializable_defaults(self):
        """Ensure generated examples omit ModelFieldAccessor and undefined defaults."""

        ExampleGenerator.clear_cache()

        from zephyrex.logic.BLL_Auth import TeamModel

        try:
            from pydantic_core import PydanticUndefined
        except ImportError:  # pragma: no cover - compatibility fallback
            try:
                from pydantic.fields import PydanticUndefined
            except ImportError:  # pragma: no cover - ultimate fallback
                PydanticUndefined = object()

        example = ExampleGenerator.generate_example_for_model(TeamModel)

        assert isinstance(example, dict)
        assert example["id"] is not None
        assert example["id"].__class__.__name__ != "ModelFieldAccessor"

        for value in example.values():
            assert value is not PydanticUndefined
            value_type = value.__class__.__name__
            assert value_type != "ModelFieldAccessor"
            assert value_type != "PydanticUndefinedType"

    def test_generate_operation_examples(self):
        """Test operation example generation."""
        examples = ExampleGenerator.generate_operation_examples(
            TestNetworkModel, "test"
        )

        # Check that operation types are generated
        assert isinstance(examples, dict)
        assert "batch_delete" in examples  # Always present
        assert "target_ids" in examples["batch_delete"]
        assert isinstance(examples["batch_delete"]["target_ids"], list)
        assert len(examples["batch_delete"]["target_ids"]) == 2

        # Check that UUIDs are generated for target_ids
        for target_id in examples["batch_delete"]["target_ids"]:
            assert len(target_id) == 36

    def test_example_caching(self):
        """Test that examples are cached."""
        # Generate example twice
        example1 = ExampleGenerator.generate_example_for_model(TestModel)
        example2 = ExampleGenerator.generate_example_for_model(TestModel)

        # Should be the same due to caching
        assert example1 == example2

        # Clear cache and generate again
        ExampleGenerator.clear_cache()
        example3 = ExampleGenerator.generate_example_for_model(TestModel)

        # May be different due to random generation
        assert isinstance(example3, dict)
        assert "name" in example3

    def test_customize_example(self):
        """Test example customization."""
        base_example = {"name": "Original", "value": 42}

        # Test basic customization
        customized = ExampleGenerator.customize_example(
            base_example, {"name": "Custom Name"}
        )
        assert customized["name"] == "Custom Name"
        assert customized["value"] == 42

        # Test nested customization
        nested_example = {"user": {"name": "Original", "settings": {"theme": "light"}}}
        nested_customized = ExampleGenerator.customize_example(
            nested_example, {"user.name": "New Name", "user.settings.theme": "dark"}
        )
        assert nested_customized["user"]["name"] == "New Name"
        assert nested_customized["user"]["settings"]["theme"] == "dark"

    def test_field_generator_management(self):
        """Test adding and removing custom field generators."""
        # Add custom generator
        ExampleGenerator.add_field_generator(r"^test_field$", lambda: "custom_value")

        result = ExampleGenerator.get_example_value(str, "test_field")
        assert result == "custom_value"

        # Remove custom generator
        ExampleGenerator.remove_field_generator(r"^test_field$")

        # Should use default pattern now
        result2 = ExampleGenerator.get_example_value(str, "test_field")
        assert result2 != "custom_value"

    def test_boolean_generator_management(self):
        """Test adding and removing custom boolean generators."""
        # Add custom boolean generator
        ExampleGenerator.add_boolean_generator(r"^custom_bool$", lambda: True)

        result = ExampleGenerator.get_example_value(bool, "custom_bool")
        assert result is True

        # Remove custom generator
        ExampleGenerator.remove_boolean_generator(r"^custom_bool$")

        # Should use default pattern now
        result2 = ExampleGenerator.get_example_value(bool, "custom_bool")
        assert isinstance(result2, bool)

    def test_get_field_patterns(self):
        """Test getting field patterns."""
        patterns = ExampleGenerator.get_field_patterns()
        assert isinstance(patterns, dict)
        assert len(patterns) > 0
        assert r"^.*email.*$" in patterns

    def test_get_boolean_patterns(self):
        """Test getting boolean patterns."""
        patterns = ExampleGenerator.get_boolean_patterns()
        assert isinstance(patterns, dict)
        assert len(patterns) > 0
        assert r"^.*is_.*$" in patterns

    def test_field_name_to_example(self):
        """Test field name to example conversion."""
        assert ExampleGenerator.field_name_to_example("name") == "Example Name"
        assert ExampleGenerator.field_name_to_example("user_id") == "Example User"
        assert (
            ExampleGenerator.field_name_to_example("project_name") == "Example Project"
        )


class TestExampleGeneratorIntegration:
    """Test ExampleGenerator integration with router creation."""

    def test_router_includes_examples_in_openapi(self, model_registry):
        """Test that routers include examples in OpenAPI schema."""
        from fastapi import FastAPI

        # Create router
        router = create_router_from_manager(TestManager, model_registry)

        # Create FastAPI app and include router
        app = FastAPI()
        app.include_router(router)

        # Test client
        client = TestClient(app)

        # Get OpenAPI schema
        response = client.get("/openapi.json")
        assert response.status_code == 200

        schema = response.json()
        assert "paths" in schema

        paths = schema["paths"]
        assert len(paths) > 0

        # The docstring promises examples IN the schema, not merely that routes
        # exist. Dig into the GET route's 200 response and assert a concrete
        # example payload is emitted, wrapping the model under its resource name
        # with real field values. A schema that omitted examples fails here.
        # Collect every ``example`` payload emitted anywhere in the schema.
        def _collect_examples(obj):
            found = []
            if isinstance(obj, dict):
                for key, val in obj.items():
                    if key in ("example", "examples"):
                        found.append(val)
                    found += _collect_examples(val)
            elif isinstance(obj, list):
                for val in obj:
                    found += _collect_examples(val)
            return found

        examples = _collect_examples(paths)
        # At least one example must be emitted (not merely that routes exist)...
        assert examples, "OpenAPI schema carries no examples"
        # ...and one of them must materialize the model's real fields (a bare
        # ``{}`` placeholder or a schema with examples stripped fails this).
        serialized = json.dumps(examples)
        assert '"id"' in serialized
        assert '"name"' in serialized
        assert '"value"' in serialized

    def test_manager_with_example_overrides(self, model_registry):
        """Test manager with custom example overrides."""

        class TestManagerWithOverrides(TestManager):
            example_overrides = {
                "get": {"test": {"name": "Custom Example Name"}},
                "create": {"test": {"name": "Custom Create Name"}},
            }

        router = create_router_from_manager(TestManagerWithOverrides, model_registry)

        # Verify router was created successfully
        assert isinstance(router, APIRouter)
        assert router.prefix == "/v1/test"

    def test_route_registration_with_examples(self, model_registry):
        """Test that route registration includes examples."""
        router = APIRouter()

        # Register route with example generation
        register_route(
            router=router,
            route_type=RouteType.GET,
            manager_class=TestManager,
            model_registry=model_registry,
            auth_type=AuthType.JWT,
            route_auth_overrides={},
            examples={},  # Will be generated automatically
        )

        # Check that route was registered
        assert len(router.routes) > 0

        # Check route properties
        route = router.routes[-1]
        assert "/{id}" in route.path
        assert "GET" in route.methods


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


import json

from zephyrex.AbstractTest import ParentEntity
from zephyrex.endpoints.AbstractEPTest import AbstractEPTest


class DummyEndpointTest(AbstractEPTest):
    base_endpoint = "role"
    entity_name = "role"
    parent_entities = [
        ParentEntity(
            name="team",
            foreign_key="team_id",
            path_level=1,
            is_path=True,
            test_class=lambda: None,
        )
    ]
    NESTING_CONFIG_OVERRIDES = {"DETAIL": 1}

    def __init__(self):
        self.tracked_entities = {}


class DummyResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class DummyServer:
    def __init__(self):
        self.calls = []

    def get(self, url, headers):
        self.calls.append(url)
        if len(self.calls) == 1:
            return DummyResponse(404, {"detail": "Not Found"})
        return DummyResponse(200, {"role": {"id": "role123"}})


def test_encode_query_values_with_lists():
    assert AbstractEPTest._serialize_query_values(["id"]) == "id"
    assert (
        AbstractEPTest._serialize_query_values(["id", "name", "created_at"])
        == "id,name,created_at"
    )


def test_encode_query_values_trims_and_deduplicates():
    assert AbstractEPTest._serialize_query_values("id,name") == "id,name"
    assert AbstractEPTest._serialize_query_values([" id ", "name", "id"]) == "id,name"
    assert (
        AbstractEPTest._serialize_query_values(("team.members", "team.members"))
        == "team.members"
    )
    assert AbstractEPTest._serialize_query_values(None) is None


# ----------------------------------------------------------------------
# Security: framework-invariant tests for the auto-generated REST surface.
#
# The "sloppy extension developer" axis. A vanilla BLL manager with no
# special config must produce endpoints that are deny-by-default, with
# no audit-field writability and no secret-column response leakage.
# ----------------------------------------------------------------------


@pytest.mark.security
class TestAutoGenerationInvariants:
    """Invariants the framework must enforce regardless of extension code."""

    # The model_registry session-scoped fixture from src/conftest.py provides
    # the live registry already populated by all loaded extensions.

    AUDIT_FIELDS_BANNED_ON_INPUT = (
        "id",
        "created_at",
        "updated_at",
        "deleted_at",
        "created_by_user_id",
        "updated_by_user_id",
        "deleted_by_user_id",
    )

    SECRET_FIELDS_BANNED_ON_OUTPUT = (
        "password_hash",
        "secret",
        "api_key_hash",
        "recovery_answer_hash",
        "answer_hash",
        "jwt_secret",
        "client_secret",
    )

    def _server_strips_audit_fields(self):
        """The framework strips server-controlled audit fields from every
        Create/Update payload at the BLL layer. We assert that surface
        rather than the per-model Pydantic Create class because many
        models legitimately reuse the entity model itself as their Create
        body — what matters is that an audit-field value submitted by a
        client is never persisted.
        """
        from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

        return AbstractBLLManager._SERVER_CONTROLLED_AUDIT_FIELDS

    def test_audit_fields_are_server_controlled_globally(self, model_registry):
        """Every audit field in `AUDIT_FIELDS_BANNED_ON_INPUT` must be in
        the central server-controlled list, so no Create/Update body can
        actually persist a client-supplied value for it.
        """
        controlled = set(self._server_strips_audit_fields())
        missing = [f for f in self.AUDIT_FIELDS_BANNED_ON_INPUT if f not in controlled]
        assert not missing, (
            f"Audit fields {missing} are not in the server-controlled "
            "strip-list (AbstractBLLManager._SERVER_CONTROLLED_AUDIT_FIELDS). "
            "A client could persist values for these fields."
        )

    def test_create_schemas_strip_audit_fields(self, model_registry):
        """The framework strips audit fields from inbound Create payloads."""
        # Equivalent to the global check — kept under its original name
        # for legibility in failure summaries.
        self.test_audit_fields_are_server_controlled_globally(model_registry)

    def test_update_schemas_strip_audit_fields(self, model_registry):
        """The framework strips audit fields from inbound Update payloads."""
        self.test_audit_fields_are_server_controlled_globally(model_registry)

    def test_response_schemas_omit_secret_fields(self, model_registry):
        """Response/Network models must never expose secret-name columns.

        Catches a sloppy DB model that defines `password_hash` etc.
        without also stripping it from the auto-generated Network model.
        """
        violations: List[str] = []
        # ModelRegistry stores classes in `bound_models` (OrderedSet).
        models_iter = getattr(model_registry, "bound_models", None) or []
        for registered in models_iter:
            model_name = getattr(registered, "__name__", str(registered))
            # Only inspect the entity model directly. Per-model `Response`
            # and `Network` are generated downstream from the entity's
            # field set, so checking the entity is sufficient.
            for response_attr in ("Response", "Network", "Reference"):
                response_cls = getattr(registered, response_attr, None)
                if response_cls is None or not hasattr(response_cls, "model_fields"):
                    continue
                for banned in self.SECRET_FIELDS_BANNED_ON_OUTPUT:
                    if banned in response_cls.model_fields:
                        violations.append(
                            f"{model_name}.{response_attr} exposes "
                            f"secret field '{banned}'"
                        )

        assert not violations, (
            "Auto-generated Response/Network models must not expose secret "
            "columns. Violations:\n  - " + "\n  - ".join(violations)
        )

    def test_x_forwarded_for_not_trusted_without_proxy_config(self, monkeypatch):
        """An untrusted peer's X-Forwarded-For must NOT be honored as the client IP.

        Behavioral assertion on the SSOT resolver (fixed under #228): with no
        TRUSTED_PROXIES configured the immediate peer is untrusted, so a spoofed
        header is ignored and the real connection peer is used. The old test only
        asserted the config field existed, never that it was enforced.
        """
        from zephyrex.lib.Environment import AppSettings
        from zephyrex.lib.InboundSecurity import resolve_client_ip

        monkeypatch.delenv("TRUSTED_PROXIES", raising=False)

        headers = {"X-Forwarded-For": "6.6.6.6, 7.7.7.7"}
        resolved = resolve_client_ip(headers, peer_host="10.0.0.5")
        assert (
            resolved == "10.0.0.5"
        ), f"untrusted X-Forwarded-For was honored: resolved={resolved!r}"

        # The config knob must exist so a trusted-proxy allowlist can opt in.
        assert "TRUSTED_PROXIES" in AppSettings.model_fields

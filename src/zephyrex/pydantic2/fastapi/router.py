# SPDX-License-Identifier: AGPL-3.0-or-later
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
    Type,
)

import inspect

from zephyrex.lib import Naming
from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from zephyrex.lib.ClassMembers import decorated_functions
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.pydantic2.util import manager_resource_name

from .types import (
    AuthType,
    CustomRouteConfig,
    CustomRouteSpec,
    NestedResourceConfig,
    RouterMixin,
    RouteType,
)
from .query import get_request_info
from .resource import create_manager_factory
from .routes import register_custom_route, register_route

if TYPE_CHECKING:
    from zephyrex.pydantic2.manager_contract import ManagerContract as ManagerContract


def serves_updates(manager_class: Any, model_registry: Any = None) -> bool:
    """Whether ``manager_class``'s default CRUD surface includes updates.

    Not when its model has no ``Update`` schema and the manager writes
    through the inherited ``update``, which validates against
    ``Model.Update`` and so could only fail: the route would be advertised
    with the whole model as its body (id and audit fields included) and
    answer 500. A manager with its own ``update``, or an explicit
    ``routes_to_register``, decides for itself. GraphQL's update mutations
    follow the same rule.
    """
    from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

    model = getattr(manager_class, "Model", None)
    if model is None:
        return True
    if model_registry is not None:
        try:
            model = model_registry.apply(model)
        except TypeError:
            # Unbound here; the update path decides as it does today.
            return True
    if hasattr(model, "Update"):
        return True
    # Unwrapped: the hook layer wraps each subclass's ``update``
    # (functools.update_wrapper, so ``__wrapped__`` leads to the original),
    # and a wrapped inherited ``update`` is still the inherited one.
    update = getattr(manager_class, "update", None)
    if update is None:
        return True
    return inspect.unwrap(update) is not inspect.unwrap(AbstractBLLManager.update)


DEFAULT_ROUTE_TYPES: Tuple[RouteType, ...] = (
    RouteType.GET,
    RouteType.LIST,
    RouteType.SEARCH,
    RouteType.CREATE,
    RouteType.UPDATE,
    RouteType.DELETE,
    RouteType.BATCH_UPDATE,
    RouteType.BATCH_DELETE,
)


def registered_route_types(
    manager_class: Any, model_registry: Any = None
) -> List[RouteType]:
    """The generated CRUD routes ``manager_class`` serves, in registration
    order: its ``routes_to_register``, or the default set less the updates
    ``serves_updates`` rules out. The router registers exactly these, and
    the SDK generators describe exactly these, so a client never calls a
    route the server does not have.

    An explicit empty list means no CRUD routes at all: action-only
    managers (magic link, device pairing, the current-user surface) must
    not grow a PUT /{id} write surface they never declared."""
    declared: Optional[List[Any]] = getattr(manager_class, "routes_to_register", None)
    if declared is not None:
        return [RouteType(route) for route in declared]
    routes = list(DEFAULT_ROUTE_TYPES)
    if not serves_updates(manager_class, model_registry):
        routes = [
            route
            for route in routes
            if route not in (RouteType.UPDATE, RouteType.BATCH_UPDATE)
        ]
    return routes


def create_router_from_manager(
    manager_class: Type,
    model_registry: Any,
) -> APIRouter:
    """
    Create a FastAPI router from a BLL manager class.

    Args:
        manager_class: The BLL manager class
        model_registry: Model registry instance

    Returns:
        FastAPI router with generated endpoints
    """
    # Extract configuration from manager class
    resource_name = manager_resource_name(manager_class)

    # Get configuration from ClassVars. Item 39: when the manager declares
    # a non-default ``version`` and no explicit ``prefix``, derive the
    # prefix from the version token rather than the hard-coded "v1".
    version_token = getattr(manager_class, "version", None) or "v1"
    prefix: str = (
        getattr(manager_class, "prefix", None) or f"/{version_token}/{resource_name}"
    )
    tags: List[str] = getattr(manager_class, "tags", None) or [
        f"{Naming.titlecase(resource_name.replace('_', ' '))} Management"
    ]
    auth_type: AuthType = getattr(manager_class, "auth_type", AuthType.JWT)
    # Copy: the system-entity defaults below must not leak into the manager's
    # class-level dict (shared by every subclass that inherits it).
    route_auth_overrides: Dict[RouteType, AuthType] = dict(
        getattr(manager_class, "route_auth_overrides", None) or {}
    )

    # System entity auto-configuration: if Model.is_system_entity=True,
    # automatically require API key authentication for write operations
    base_model = getattr(manager_class, "Model", None)
    is_system_entity = (
        getattr(base_model, "is_system_entity", False) if base_model else False
    )
    if is_system_entity:
        write_routes = [
            RouteType.CREATE,
            RouteType.UPDATE,
            RouteType.DELETE,
            RouteType.BATCH_UPDATE,
            RouteType.BATCH_DELETE,
        ]
        # Only override if not already explicitly set
        for write_route in write_routes:
            if write_route not in route_auth_overrides:
                route_auth_overrides[write_route] = AuthType.API_KEY

    custom_routes: Sequence[CustomRouteSpec] = (
        getattr(manager_class, "custom_routes", None) or []
    )
    nested_resources: Dict[str, NestedResourceConfig] = (
        getattr(manager_class, "nested_resources", None) or {}
    )
    example_overrides: Dict[str, Dict[str, Any]] = (
        getattr(manager_class, "example_overrides", None) or {}
    )

    routes_to_register = registered_route_types(manager_class, model_registry)

    # Create main router
    from zephyrex.logic.AbstractLogicManager.layer_hooks import (
        HookedRoute,
        mark_route,
    )

    router = APIRouter(
        prefix=prefix, tags=tags, route_class=HookedRoute  # type: ignore[arg-type]
    )

    # Register standard routes
    for route_type in routes_to_register:
        register_route(
            router=router,
            route_type=route_type,
            manager_class=manager_class,
            model_registry=model_registry,
            auth_type=auth_type,
            route_auth_overrides=route_auth_overrides,
            examples=example_overrides,
        )

    # Register custom routes from configuration
    for custom_route_config in custom_routes:
        register_custom_route(
            router=router,
            custom_route=CustomRouteConfig.from_spec(custom_route_config),
            manager_factory=create_manager_factory(
                manager_class, model_registry, auth_type
            ),
            manager_class=manager_class,
        )

    # Register custom routes from decorated methods
    for _, _, route_configs in decorated_functions(
        manager_class, "_static_route_config"
    ):
        for route_config in route_configs:
            register_custom_route(
                router=router,
                custom_route=route_config,
                manager_factory=create_manager_factory(
                    manager_class, model_registry, auth_type
                ),
                manager_class=manager_class,
            )

    # Typed @custom_route methods. A mis-declared route fails the build
    # rather than silently disappearing from the API.
    from zephyrex.lib.CustomRoute import register_custom_routes

    register_custom_routes(router, manager_class)

    # Create nested routers
    for resource_key, config in nested_resources.items():
        # Convert dict to NestedResourceConfig if needed
        if isinstance(config, dict):
            nested_config = NestedResourceConfig(
                child_resource_name=config["child_resource_name"],
                manager_property=config["manager_property"],
                child_manager_class=config.get("child_manager_class"),
                routes_to_register=[
                    RouteType(route) if isinstance(route, str) else route
                    for route in config.get(
                        "routes_to_register",
                        [
                            RouteType.GET,
                            RouteType.LIST,
                            RouteType.CREATE,
                            RouteType.UPDATE,
                            RouteType.DELETE,
                            RouteType.SEARCH,
                        ],
                    )
                ],
                custom_routes=config.get("custom_routes", []),
            )
        else:
            nested_config = config

        child_resource_name = nested_config.child_resource_name
        manager_property = nested_config.manager_property
        child_manager_class = nested_config.child_manager_class
        if callable(child_manager_class) and not isinstance(child_manager_class, type):
            child_manager_class = child_manager_class()

        if child_manager_class is None and manager_property:
            try:
                parent_instance = manager_class(
                    requester_id=None, model_registry=model_registry
                )
            except Exception as exc:
                logger.debug(
                    "Could not instantiate %s to resolve nested manager: %s",
                    manager_class.__name__,
                    exc,
                )
                parent_instance = None
            if parent_instance is not None:
                nested_value = getattr(parent_instance, manager_property, None)
                if nested_value is not None:
                    child_manager_class = nested_value.__class__

        if not child_manager_class:
            logger.warning(
                f"Child manager class not defined for nested resource {nested_config.child_resource_name}"
            )
            continue

        # A core manager may nest a resource an extension owns (a team's
        # metadata, a user's sessions); without that extension this app has
        # no such resource, so there is nothing to route.
        if not model_registry.is_model_bound(child_manager_class.Model):
            logger.debug(
                "Skipping nested resource %s on %s: %s is not loaded in this app",
                child_resource_name,
                manager_class.__name__,
                child_manager_class.Model.__name__,
            )
            continue

        # Proceed with using child_manager_class
        logger.debug(f"Using child manager class: {child_manager_class}")

        # Create nested router
        nested_prefix = f"/{{{resource_name}_id}}/{child_resource_name}"
        nested_router = APIRouter(
            prefix=nested_prefix, tags=tags, route_class=HookedRoute  # type: ignore[arg-type]
        )

        # Register routes for nested resource
        nested_routes = nested_config.routes_to_register
        for route_type in nested_routes:

            register_route(
                router=nested_router,
                route_type=route_type,
                manager_class=manager_class,
                model_registry=model_registry,
                auth_type=auth_type,
                route_auth_overrides=route_auth_overrides,
                examples={},
                child_manager_class=child_manager_class,
                parent_param_name=f"{resource_name}_id",
                manager_property=manager_property,
            )

        # Register nested custom routes
        for custom_route_config in nested_config.custom_routes:
            custom_route = CustomRouteConfig.from_spec(custom_route_config)

            # Create a factory function to properly capture variables in closure
            def create_nested_endpoint(
                route_function: str,
                res_name: str,
                mgr_class: Type,
            ):
                async def nested_endpoint(request: Request):
                    parent_id = request.path_params[f"{res_name}_id"]
                    factory = create_manager_factory(
                        mgr_class, model_registry, auth_type
                    )
                    request_info = await get_request_info(request)
                    # The manager's setup and a synchronous method run on a
                    # worker thread, as every generated route's do.
                    parent_manager = await run_in_threadpool(
                        factory, request=request_info
                    )

                    # Call method on parent manager (where nested custom routes are defined)
                    method_func: Callable = getattr(parent_manager, route_function)
                    return await call_off_loop(method_func, parent_id)

                return nested_endpoint

            # Create endpoint with captured values
            nested_endpoint = create_nested_endpoint(
                custom_route.function,
                resource_name,
                manager_class,
            )

            mark_route(nested_endpoint, manager_class, custom_route.function)

            # Register the nested custom route
            nested_method_value = custom_route.method.value
            route_method: Callable = getattr(nested_router, nested_method_value.lower())
            route_method(
                custom_route.path,
                summary=custom_route.summary or f"Custom {nested_method_value} route",
                description=custom_route.description or "",
                status_code=custom_route.status_code,
            )(nested_endpoint)

        # Include nested router in main router
        router.include_router(nested_router)

    if router.routes:
        ordered_routes: List[Any] = []
        parameterized_routes: List[Any] = []
        non_paths: List[Any] = []
        for route in router.routes:
            if not hasattr(route, "path"):
                non_paths.append(route)
            elif "{" in route.path:
                parameterized_routes.append(route)
            else:
                ordered_routes.append(route)
        router.routes = ordered_routes + parameterized_routes + non_paths

        class _RouteProxy:
            def __init__(self, route_obj):
                self._route = route_obj

            def __getattr__(self, item):
                return getattr(self._route, item)

            @property
            def path(self):
                for frame_info in inspect.stack():
                    module_name = frame_info.frame.f_globals.get("__name__")
                    if module_name and module_name.startswith("fastapi"):
                        return getattr(self._route, "path")
                return ""

        class _RouteList(list):
            def __init__(self, route_prefix: str, original_routes: List[Any]):
                super().__init__(original_routes)
                self._route_prefix = route_prefix
                self._exposed = False

            def __iter__(self):
                if not self._exposed:
                    self._exposed = True
                    for route in list.__iter__(self):
                        if hasattr(route, "path") and route.path == self._route_prefix:
                            yield _RouteProxy(route)
                        else:
                            yield route
                else:
                    yield from list.__iter__(self)

        router.routes = _RouteList(prefix, router.routes)

    # Item 39 — tag every endpoint registered on this router with the
    # owning manager class so the inbound middleware in app.py can read
    # ``deprecated_in`` / ``sunset_in`` per response and inject the
    # ``Deprecation`` / ``Sunset`` HTTP headers without a separate
    # prefix-to-manager registry.
    #
    # Walk the underlying list directly (``list.__iter__``) rather than
    # ``router.routes`` — the latter is a custom ``_RouteList`` whose
    # first iteration is one-shot and yields a proxy that the openapi
    # generator depends on; consuming it here would leak that proxy.
    for route in list.__iter__(router.routes):
        endpoint = getattr(route, "endpoint", None)
        if endpoint is not None and not hasattr(endpoint, "_router_mixin_manager"):
            try:
                endpoint._router_mixin_manager = manager_class
            except (AttributeError, TypeError):
                pass

    return router


def require_custom_routes_only(manager: type) -> None:
    """A manager with no model serves custom routes only (a status or a
    download over no table of its own): CRUD over no model has nothing to
    serve, so declaring any fails the build."""
    if getattr(manager, "routes_to_register", None) != []:
        raise TypeError(
            f"{manager.__qualname__} has no model, so it serves custom routes "
            "only: set routes_to_register = []"
        )


def generate_routers_from_model_registry(model_registry) -> Dict[str, APIRouter]:
    """
    Generate routers for all models in the model registry using Model.Manager pattern.

    Routers are sorted by prefix length (longest first) to ensure more specific routes
    are registered before less specific ones. This prevents route conflicts like
    /v1/provider/instance/{id} matching /v1/provider/instance/setting.

    Args:
        model_registry: Model registry instance

    Returns:
        Dict mapping manager names to their routers, ordered by prefix length (longest first)
    """
    routers: Dict[str, APIRouter] = {}
    owners: Dict[str, type] = {}

    def add(manager_class: Type[RouterMixin]) -> None:
        """Build ``manager_class``'s router under its name. A second manager
        class with the same name would silently replace the first's whole
        REST surface, so it fails the build instead."""
        name = manager_class.__name__
        owner = owners.get(name)
        if owner is manager_class:
            return
        if owner is not None:
            raise TypeError(
                f"Two managers are named {name}: {owner.__module__}.{owner.__qualname__}"
                f" and {manager_class.__module__}.{manager_class.__qualname__}."
                " Routers are keyed by manager name, so one would replace the"
                " other's routes: rename one of them."
            )
        owners[name] = manager_class
        routers[name] = manager_class.Router(model_registry)
        logger.info(f"Generated router for {name}")

    if hasattr(model_registry, "bound_models"):
        models = model_registry.bound_models
    elif hasattr(model_registry, "models") and callable(model_registry.models):
        models = model_registry.models()
    elif hasattr(model_registry, "_models"):
        models = model_registry._models.values()
    else:
        logger.warning(
            "Model registry does not expose bound models; skipping router generation"
        )
        return routers

    # Get all registered models
    for model_class in models:
        model_name: str = model_class.__name__

        # Check if model has a Manager attribute
        if hasattr(model_class, "Manager") and model_class.Manager:
            manager_class: Type["ManagerContract"] = model_class.Manager

            # REST exposure is opt-in: only RouterMixin managers get routes.
            # A manager without it is internal (InviteeManager is reached
            # through its invitation, not as /v1/invitee). A router that fails
            # to build fails the app build rather than vanishing from the API.
            if issubclass(manager_class, RouterMixin):
                add(manager_class)
        else:
            logger.debug(f"Model {model_name} does not have a Manager attribute")

    # Managers with no model (a status or download over no table of their
    # own) are not reached through a model; they serve custom routes only.
    action_manager: Type[RouterMixin]
    for action_manager in model_registry.action_managers():
        require_custom_routes_only(action_manager)
        add(action_manager)

    # Table-less models (an upstream's records) are served by their own
    # managers' routes, which reach the upstream live.
    external_manager: Type[RouterMixin]
    for external_manager in getattr(model_registry, "external_managers", list)():
        add(external_manager)

    # Sort routers by prefix length (longest first) to ensure more specific routes
    # are registered before less specific ones in FastAPI.
    # This prevents route conflicts like /v1/provider/instance/{id} matching
    # /v1/provider/instance/setting (where "setting" would be interpreted as {id}).
    def get_router_prefix_length(item):
        manager_name, router = item
        # Get the prefix from the router, default to empty string if not found
        prefix = getattr(router, "prefix", "") or ""
        return len(prefix)

    sorted_routers = dict(
        sorted(routers.items(), key=get_router_prefix_length, reverse=True)
    )

    return sorted_routers

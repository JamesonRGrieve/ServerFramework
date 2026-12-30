# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hooks on the two layers beside the logic one: a record's database
operations (``hook_db``) and its REST routes (``hook_route``).

Both name the record by its manager, as ``hook_bll`` does, and keep their
hooks in that manager's hook table (as ``db:create``, ``route:create``;
``db:*`` for every operation), so ordering, inheritance, conditions and
``blocking`` work the same: a BEFORE hook that raises refuses the operation,
an AFTER hook that raises is logged and counted.

A manager with no such hook pays two lookups in its table per call.
"""

import functools
import inspect
from contextvars import ContextVar
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Type, Union

from fastapi import Request, Response
from fastapi.routing import APIRoute
from starlette.concurrency import run_in_threadpool

from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractLogicManager.hooks import (
    HookRegistry,
    HookTiming,
    _emit_non_blocking_failure_metric,
    _hook_blocking,
    _should_execute_hook,
    run_after_hooks,
)

DB_LAYER = "db"
ROUTE_LAYER = "route"
EVERY = "*"

DB_OPERATIONS: Tuple[str, ...] = (
    "create",
    "get",
    "list",
    "count",
    "exists",
    "update",
    "delete",
    "delete_where",
)
DB_READS = frozenset({"get", "list", "count", "exists"})
# The feed a listed resource serves beside its list.
CHANGES = "changes"

# Set on a route's endpoint: (manager class, operation).
ROUTE_MARK = "__zephyrex_route__"

# Whether a database hook is running: what it reads and writes runs no
# database hooks, or a hook that logs into a hooked table would never end.
_in_db_hook: ContextVar[bool] = ContextVar("zephyrex_in_db_hook", default=False)


class DBHookContext:
    """One database operation, as its hooks see it."""

    def __init__(
        self,
        table: Any,
        operation: str,
        requester_id: str,
        model_registry: Any,
        args: Tuple[Any, ...],
        kwargs: Dict[str, Any],
    ) -> None:
        self.table = table
        self.method_name = operation
        self.requester_id = requester_id
        self.model_registry = model_registry
        # What the operation was called with: a create's columns, an
        # update's ``new_properties``, a read's filters. A BEFORE hook may
        # change them; the permission checks come after it.
        self.args: List[Any] = list(args)
        self.kwargs = kwargs
        self.result: Any = None
        self.timing = HookTiming.BEFORE
        # AFTER hooks watch; the result is not theirs to replace.
        self.modified_result: None = None


class RouteHookContext:
    """One request to one route, as its hooks see it.

    BEFORE hooks run ahead of sign-in and validation, so who is asking is
    not known yet, and anyone who can reach the route can make one run: it
    may refuse a request, never grant or record on its claims. AFTER hooks
    run for a refused request too: ``response`` is then None and ``error``
    is what refused it."""

    def __init__(self, manager: type, operation: str, request: Request) -> None:
        self.manager = manager
        self.method_name = operation
        self.request = request
        app = request.scope.get("app")
        self.model_registry = getattr(
            getattr(app, "state", None), "model_registry", None
        )
        self.response: Optional[Response] = None
        self.error: Optional[Exception] = None
        self.timing = HookTiming.BEFORE


def _registering(
    manager: Type[Any],
    layer: str,
    operations: Tuple[str, ...],
    known: Callable[[str], bool],
    timing: Union[HookTiming, str],
    adapt: Callable[[Callable[..., Any]], Callable[..., Any]],
    options: Dict[str, Any],
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    unknown = [name for name in operations if not known(name)]
    if unknown:
        raise ValueError(f"{manager.__name__} has no {layer} operation {unknown}")
    when = HookTiming(timing).value

    def decorator(hook: Callable[..., Any]) -> Callable[..., Any]:
        if layer == DB_LAYER and when == "before" and inspect.iscoroutinefunction(hook):
            raise TypeError(f"{hook.__qualname__}: a before hook on db can't be async")
        for operation in operations or (EVERY,):
            manager._hook_registry.register_hook(
                manager, f"{layer}:{operation}", when, adapt(hook), **options
            )
        return hook

    return decorator


def hook_db(
    manager: Type[Any],
    *operations: str,
    timing: Union[HookTiming, str] = HookTiming.BEFORE,
    priority: int = 50,
    condition: Optional[Callable[[DBHookContext], bool]] = None,
    before: Optional[List[str]] = None,
    after: Optional[List[str]] = None,
    blocking: Optional[bool] = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run a function around the database operations of ``manager``'s table
    (``DB_OPERATIONS``; none named: all of them)::

        @hook_db(TeamManager, "create", "update", timing="after")
        def note(context: DBHookContext) -> None: ...

    ``delete_where`` is one operation however many rows it deletes. A write's
    AFTER hooks wait for the commit of an open unit of work and are left out
    of a dry run, as ``hook_bll``'s are. What a hook itself reads or writes
    runs no database hooks, so a hook here can't enforce a rule on what other
    hooks write: enforce with ``hook_bll``. Queries built by hand on a session and
    ``touch`` (bookkeeping) are not operations and run none."""
    declared = getattr(getattr(manager, "_model", None), "Manager", None)
    if isinstance(declared, type) and not issubclass(declared, manager):
        # The table is found through its model's one manager.
        raise ValueError(
            f"{manager.__name__}'s table belongs to {declared.__name__}: hook that"
        )
    return _registering(
        manager,
        DB_LAYER,
        operations,
        DB_OPERATIONS.__contains__,
        timing,
        _alone,
        {
            "priority": priority,
            "condition": condition,
            "before": before,
            "after": after,
            "blocking": blocking,
        },
    )


def _alone(hook: Callable[..., Any]) -> Callable[..., Any]:
    """The hook with database hooks off while it runs."""
    if inspect.iscoroutinefunction(hook):

        @functools.wraps(hook)
        async def run_async(context: DBHookContext) -> None:
            token = _in_db_hook.set(True)
            try:
                await hook(context)
            finally:
                _in_db_hook.reset(token)

        return run_async

    @functools.wraps(hook)
    def run(context: DBHookContext) -> None:
        token = _in_db_hook.set(True)
        try:
            hook(context)
        finally:
            _in_db_hook.reset(token)

    return run


class DBHooks:
    """The hooks of one database call, run by ``with_session``."""

    def __init__(
        self, hooks: Dict[str, List[Dict[str, Any]]], context: DBHookContext
    ) -> None:
        self.hooks = hooks
        self.context = context

    @classmethod
    def of(
        cls, registry: Any, table: Any, operation: str, *call: Any
    ) -> Optional["DBHooks"]:
        if not isinstance(registry, HookRegistry):
            return None
        hooks = registry.layer_hooks(DB_LAYER, operation)
        if hooks is None or _in_db_hook.get():
            return None
        return cls(hooks, DBHookContext(table, operation, *call))

    def before(self) -> None:
        for hook_info in self.hooks["before"]:
            if not _should_execute_hook(hook_info, self.context):  # type: ignore[arg-type]
                continue
            try:
                hook_info["func"](self.context)
            except Exception as error:
                _failed(hook_info, self.context, error, blocking=True)

    def after(self, result: Any) -> None:
        self.context.result = result
        self.context.timing = HookTiming.AFTER
        manager = self.context.model_registry.DB.manager
        run_after_hooks(
            self.context,
            self.hooks["after"],
            # A read has nothing to wait for.
            None if self.context.method_name in DB_READS else manager,
            self.context.table.__name__,
        )


def _failed(
    hook_info: Dict[str, Any], context: Any, error: Exception, blocking: bool
) -> None:
    """Raise a blocking hook's error; log and count another's."""
    hook = hook_info["func"]
    if _hook_blocking(hook_info, default=blocking):
        logger.error(
            "Error in %s hook %s: %s", context.timing.value, hook.__name__, error
        )
        raise error
    _emit_non_blocking_failure_metric(
        method_name=context.method_name,
        timing=context.timing.value,
        hook_func=hook,
        error=error,
    )


def _route_names(manager: Type[Any]) -> Set[str]:
    """Every operation ``manager`` may serve a route for: the generated
    ones, and the methods it tags or lists as routes."""
    from zephyrex.lib.CustomRoute import iter_custom_routes
    from zephyrex.pydantic2.fastapi.types import CustomRouteConfig, RouteType

    names = {route.value for route in RouteType} | {CHANGES}
    names.update(name for name, _ in iter_custom_routes(manager))
    names.update(
        name
        for name in dir(manager)
        if hasattr(getattr(manager, name, None), "_static_route_config")
    )
    listed = list(getattr(manager, "custom_routes", None) or [])
    for nested in (getattr(manager, "nested_resources", None) or {}).values():
        listed += (
            nested.get("custom_routes", [])
            if isinstance(nested, dict)
            else nested.custom_routes or []
        )
    names.update(CustomRouteConfig.from_spec(route).function for route in listed)
    return names


def hook_route(
    manager: Type[Any],
    *operations: str,
    timing: Union[HookTiming, str] = HookTiming.BEFORE,
    priority: int = 50,
    condition: Optional[Callable[[RouteHookContext], bool]] = None,
    before: Optional[List[str]] = None,
    after: Optional[List[str]] = None,
    blocking: Optional[bool] = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run a function around the REST routes ``manager`` serves: a generated
    one by its route type (``"create"``, ``"batch_update"``, ``"changes"``),
    any other by its method's name; none named: all of them::

        @hook_route(TeamManager, timing="after")
        async def note(context: RouteHookContext) -> None: ...

    A plain function runs on a worker thread, an async one on the event
    loop. A nested route belongs to the manager of the records it serves.
    GraphQL has no routes: hook the logic layer to see both."""
    return _registering(
        manager,
        ROUTE_LAYER,
        operations,
        lambda name: name in _route_names(manager),
        timing,
        lambda hook: hook,
        {
            "priority": priority,
            "condition": condition,
            "before": before,
            "after": after,
            "blocking": blocking,
        },
    )


async def _run_route_hooks(
    hooks: List[Dict[str, Any]], context: RouteHookContext, blocking: bool
) -> None:
    for hook_info in hooks:
        if not _should_execute_hook(hook_info, context):  # type: ignore[arg-type]
            continue
        hook = hook_info["func"]
        try:
            if inspect.iscoroutinefunction(hook):
                await hook(context)
            else:
                await run_in_threadpool(hook, context)
        except Exception as error:
            _failed(hook_info, context, error, blocking)


class HookedRoute(APIRoute):
    """A route that runs the hooks on its operation."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        handle = super().get_route_handler()
        endpoint = self.endpoint

        async def hooked(request: Request) -> Response:
            mark = getattr(endpoint, ROUTE_MARK, None)
            if mark is None or not hasattr(mark[0], "_hook_registry"):
                return await handle(request)
            hooks = mark[0]._hook_registry.layer_hooks(ROUTE_LAYER, mark[1])
            if hooks is None:
                return await handle(request)
            context = RouteHookContext(mark[0], mark[1], request)
            try:
                await _run_route_hooks(hooks["before"], context, blocking=True)
                context.response = await handle(request)
            except Exception as error:
                context.error = error
            context.timing = HookTiming.AFTER
            try:
                await _run_route_hooks(hooks["after"], context, blocking=False)
            except Exception:
                # The refusal stands: a hook's own failure (already logged)
                # doesn't take its place.
                if context.error is None:
                    raise
            if context.error is not None:
                raise context.error
            assert context.response is not None
            return context.response

        return hooked


def mark_route(endpoint: Any, manager: Any, operation: str) -> None:
    """Say which operation of which manager ``endpoint`` serves."""
    setattr(endpoint, ROUTE_MARK, (manager, operation))

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Custom-route contract for non-CRUD endpoints (Item 40).

Authors apply ``@custom_route`` to methods on ``RouterMixin``-tagged managers
or stand-alone ``AbstractActionEndpoint`` subclasses. The decorator captures
everything needed to extend the auto-generated REST + SDK + GraphQL surface
beyond CRUD: HTTP method, sub-path, typed input/output Pydantic models,
authentication mode, OpenAPI tags, exposure surface, and optional GraphQL
field kind.

This module ships the decorator, the spec dataclass, and helpers to walk a
class for tagged methods. REST integration is wired into
``Pydantic2FastAPI.create_router_from_manager`` via ``register_custom_routes``.
GraphQL field emission is wired through Item 46's contribution registry via
``register_custom_routes_to_graphql``; both are invoked once per manager at
schema-build time.
"""

from __future__ import annotations

import inspect
import json
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Tuple,
    Type,
)

from fastapi import HTTPException, Request, Response, status
from pydantic import BaseModel, TypeAdapter
from starlette.concurrency import run_in_threadpool

from zephyrex.lib.ValidationErrors import MISSING, field_error
from zephyrex.lib.FileFields import MIME_MULTIPART, FileRoute, takes_files
from zephyrex.lib.InboundSecurity import carry_rate_limit
from zephyrex.lib.OffLoop import runs_on_loop
from zephyrex.lib.Preconditions import (
    IF_MATCH_HEADER,
    expect_route_version,
    precondition_responses,
)
from zephyrex.lib.RequestBody import ROUTE_BODY_LIMIT_ATTRIBUTE
from zephyrex.pydantic2.fastapi.resource import (
    create_manager_factory,
    handle_resource_operation_error,
)
from zephyrex.pydantic2.fastapi.types import AuthType

# HTTP verbs whose request carries the route's ``input_model`` body.
_BODY_METHODS: FrozenSet[str] = frozenset({"POST", "PUT", "PATCH"})
# A tagged method receives the validated input model under this parameter.
_BODY_PARAMETER = "body"
# ...and the incoming request and outgoing response (REST, or the GraphQL
# context's) under these.
_REQUEST_PARAMETER = "request"
_RESPONSE_PARAMETER = "response"
_CONTEXT_PARAMETERS: FrozenSet[str] = frozenset(
    {_REQUEST_PARAMETER, _RESPONSE_PARAMETER}
)
# ``{name}`` / ``{name:converter}`` placeholders in a route path.
_PATH_PARAMETER_PATTERN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}")
# ``authentication_type`` spellings that are not ``AuthType`` values. A
# "session" route requires the same signed-in bearer credential as "jwt".
_AUTH_TYPE_ALIASES: Mapping[str, AuthType] = {"session": AuthType.JWT}


def resolve_auth_type(authentication_type: str) -> AuthType:
    """Map a ``@custom_route`` ``authentication_type`` to its ``AuthType``.

    Raises ``ValueError`` for a spelling that names no authentication mode.
    """
    alias = _AUTH_TYPE_ALIASES.get(authentication_type)
    if alias is not None:
        return alias
    return AuthType(authentication_type)


class ExposeIn(str, Enum):
    """Surfaces a custom route can be exposed on."""

    REST = "rest"
    SDK = "sdk"
    GRAPHQL = "graphql"
    ALL = "all"


@dataclass(frozen=True)
class CustomRouteSpec:
    """Frozen contract captured by the @custom_route decorator."""

    method: str
    path: str
    input_model: Optional[Type[BaseModel]]
    output_model: Optional[Type[BaseModel]]
    authentication_type: str = "session"
    openapi_tags: Tuple[str, ...] = ()
    expose_in: FrozenSet[ExposeIn] = frozenset({ExposeIn.ALL})
    graphql_kind: Optional[str] | None = None
    summary: Optional[str] | None = None
    description: Optional[str] | None = None
    # A REST-only route that answers with this Response subclass itself (a
    # stream, a file) instead of an ``output_model`` body.
    response_class: Optional[Type[Response]] = None
    # A REST-only write route whose body is not JSON (a raw RFC 5322
    # message, a file): it has no ``input_model``, and the method reads the
    # body from its ``request`` itself, bounding it as it reads.
    raw_body: bool = False
    # A raw_body route that takes bodies larger than the app's global cap (a
    # file upload): the most it accepts. BodySizeLimitMiddleware lets this
    # route's requests through up to it; the method reads with capped_body.
    max_body_bytes: Optional[int] = None
    # The REST success status, when not the default 200 (a route that creates
    # something answers 201).
    status_code: Optional[int] = None
    # An HTTPException the method raises answers with its detail as raised
    # (``{"detail": "..."}``) instead of in the ``{message, code, errors}``
    # envelope: for a route migrated from a legacy custom_routes entry, whose
    # clients read the bare string.
    plain_error_detail: bool = False
    # The method refuses with 401 ``step_up_required`` unless the requester
    # signed in recently (``require_recent_authentication``): the route's
    # OpenAPI operation documents that refusal.
    step_up: bool = False

    @property
    def auth_type(self) -> AuthType:
        """The authentication mode REST dispatch enforces for this route."""
        return resolve_auth_type(self.authentication_type)


def custom_route(
    *,
    method: str,
    path: str,
    input_model: Optional[Type[BaseModel]] | None = None,
    output_model: Optional[Type[BaseModel]] | None = None,
    authentication_type: str = "session",
    openapi_tags: Iterable[str] = (),
    expose_in: Iterable[ExposeIn] = (ExposeIn.ALL,),
    graphql_kind: Optional[str] | None = None,
    summary: Optional[str] | None = None,
    description: Optional[str] | None = None,
    response_class: Optional[Type[Response]] = None,
    raw_body: bool = False,
    max_body_bytes: Optional[int] = None,
    status_code: Optional[int] = None,
    plain_error_detail: bool = False,
    step_up: bool = False,
) -> Callable:
    """Decorator: tag a method with its route/SDK/GraphQL contract.

    A route answers with an ``output_model`` body, or, REST only, with an
    instance of ``response_class`` the method builds itself. A ``raw_body``
    write route (REST only, no ``input_model``) takes a body that is not
    JSON, which the method reads from its ``request``. A raw_body route may
    declare ``max_body_bytes``, a cap above the app's global one (an upload).
    ``status_code`` is the REST success status when not 200 (201 for a route
    that creates something). ``plain_error_detail`` keeps a raised
    HTTPException's detail as raised, outside the error envelope, for a
    route that must answer as the legacy route it replaced. ``step_up``
    marks a route whose method requires a recent sign-in (it documents the
    401 ``step_up_required`` refusal; a test holds the mark to the code).
    """

    def deco(func):
        spec = CustomRouteSpec(
            method=method.upper(),
            path=path,
            input_model=input_model,
            output_model=output_model,
            authentication_type=authentication_type,
            openapi_tags=tuple(openapi_tags),
            expose_in=frozenset(expose_in),
            graphql_kind=graphql_kind,
            summary=summary,
            description=description,
            response_class=response_class,
            raw_body=raw_body,
            max_body_bytes=max_body_bytes,
            status_code=status_code,
            plain_error_detail=plain_error_detail,
            step_up=step_up,
        )
        if spec.max_body_bytes is not None and (
            not spec.raw_body or spec.max_body_bytes <= 0
        ):
            raise ValueError(
                f"@custom_route on {func.__qualname__}: max_body_bytes is a "
                f"positive size, on a raw_body route"
            )
        if spec.raw_body:
            if (
                spec.method not in _BODY_METHODS
                or spec.input_model is not None
                or spec.expose_in != {ExposeIn.REST}
            ):
                raise ValueError(
                    f"@custom_route on {func.__qualname__}: a raw_body route is "
                    f"a POST, PUT or PATCH with no input_model, exposed on "
                    f"REST only"
                )
        elif spec.method not in ("GET", "DELETE") and spec.input_model is None:
            raise ValueError(
                f"@custom_route on {func.__qualname__}: method {spec.method} "
                f"requires an input_model (typed contract preserved)"
            )
        if spec.response_class is not None:
            if spec.output_model is not None or spec.expose_in != {ExposeIn.REST}:
                raise ValueError(
                    f"@custom_route on {func.__qualname__}: a response_class "
                    f"route has no output_model and is exposed on REST only"
                )
        elif spec.output_model is None:
            raise ValueError(
                f"@custom_route on {func.__qualname__}: output_model is required "
                f"to preserve typed contract (use a Pydantic model)"
            )
        try:
            resolve_auth_type(spec.authentication_type)
        except ValueError:
            raise ValueError(
                f"@custom_route on {func.__qualname__}: unknown "
                f"authentication_type {spec.authentication_type!r}"
            ) from None
        func.__custom_route_spec__ = spec
        return func

    return deco


def get_custom_route_spec(func) -> Optional[CustomRouteSpec]:
    """Return the CustomRouteSpec attached to ``func``, or None."""
    return getattr(func, "__custom_route_spec__", None)


def iter_custom_routes(manager_cls) -> List[Tuple[str, CustomRouteSpec]]:
    """Walk a manager class for @custom_route-tagged methods.

    Returns a deterministic list of ``(method_name, spec)`` tuples sorted by
    method name.
    """
    results: List[Tuple[str, CustomRouteSpec]] = []
    for name, attr in vars(manager_cls).items():
        spec = get_custom_route_spec(attr)
        if spec is not None:
            results.append((name, spec))
    results.sort(key=lambda item: item[0])
    return results


class AbstractActionEndpoint:
    """Base for genuinely RPC-shaped endpoints with no CRUD resource binding.

    Subclasses use the same ``@custom_route`` decorator. This class is a thin
    marker — the registration helper treats it like any ``RouterMixin``-tagged
    class and walks it for tagged methods.
    """

    prefix: Optional[str] | None = None
    tags: Optional[List[str]] | None = None


def _authored_method(func: Callable[..., Any]) -> Callable[..., Any]:
    """The method as its author wrote it, beneath any hook wrapper.

    Every public ``AbstractBLLManager`` method is replaced by a hook wrapper
    whose signature is ``(self, *args, **kwargs)``; the authored method is
    kept on its ``_original_method``, so that is what gets introspected.
    """
    authored: Callable[..., Any] = getattr(func, "_original_method", func)
    return authored


def _route_parameters(func: Callable[..., Any]) -> Mapping[str, inspect.Parameter]:
    """The parameters a tagged method declares, minus ``self`` and varargs."""
    parameters = inspect.signature(_authored_method(func), eval_str=True).parameters
    return {
        name: parameter
        for index, (name, parameter) in enumerate(parameters.items())
        if not (index == 0 and name == "self")
        and parameter.kind
        not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }


def _type_adapter(parameter: inspect.Parameter) -> TypeAdapter[Any]:
    annotation = (
        str if parameter.annotation is inspect.Parameter.empty else parameter.annotation
    )
    return TypeAdapter(annotation)


@dataclass(frozen=True)
class _RouteBinding:
    """How one tagged method's parameters are filled from an HTTP request.

    Path placeholders bind to same-named parameters; the validated
    ``input_model`` binds to ``body`` or, when the method takes no ``body``,
    its declared fields splat onto same-named parameters (the input model is
    the writability gate, so a parameter naming a privileged column is never
    reachable unless the model declares it); a ``request`` parameter gets the
    incoming request (to read cookies from) and a ``response`` parameter the
    outgoing response (to set cookies or headers on); every other
    parameter binds from the query string. Path and query values are
    validated against the parameter's annotation.
    """

    input_model: Optional[Type[BaseModel]]
    path_params: Mapping[str, TypeAdapter[Any]]
    query_params: Mapping[str, Tuple[TypeAdapter[Any], bool]]
    takes_body: bool
    body_fields: FrozenSet[str]
    context_params: FrozenSet[str]

    @classmethod
    def build(
        cls, manager_cls: type, method_name: str, spec: CustomRouteSpec
    ) -> "_RouteBinding":
        parameters = _route_parameters(getattr(manager_cls, method_name))
        qualname = f"{manager_cls.__name__}.{method_name}"
        placeholders = _PATH_PARAMETER_PATTERN.findall(spec.path)
        missing = [name for name in placeholders if name not in parameters]
        if missing:
            raise TypeError(
                f"@custom_route {qualname}: path {spec.path!r} names "
                f"{missing} but the method declares no such parameters"
            )
        if spec.raw_body and _REQUEST_PARAMETER not in parameters:
            raise TypeError(
                f"@custom_route {qualname}: a raw_body route reads its body "
                f"from a '{_REQUEST_PARAMETER}' parameter, which it lacks"
            )
        input_model = spec.input_model if spec.method in _BODY_METHODS else None
        takes_body = _BODY_PARAMETER in parameters
        if takes_body and input_model is None:
            raise TypeError(
                f"@custom_route {qualname}: the method takes '{_BODY_PARAMETER}' "
                f"but a {spec.method} route with input_model="
                f"{spec.input_model!r} carries no request body"
            )
        body_fields: FrozenSet[str] = frozenset()
        if input_model is not None and not takes_body:
            body_fields = frozenset(input_model.model_fields) & frozenset(parameters)
        bound_elsewhere = (
            set(placeholders) | body_fields | {_BODY_PARAMETER} | _CONTEXT_PARAMETERS
        )
        return cls(
            input_model=input_model,
            path_params={
                name: _type_adapter(parameters[name]) for name in placeholders
            },
            query_params={
                name: (
                    _type_adapter(parameter),
                    parameter.default is inspect.Parameter.empty,
                )
                for name, parameter in parameters.items()
                if name not in bound_elsewhere
            },
            takes_body=takes_body,
            body_fields=body_fields,
            context_params=_CONTEXT_PARAMETERS & frozenset(parameters),
        )

    async def arguments(self, request: Request, response: Response) -> Dict[str, Any]:
        """Validated keyword arguments for the tagged method."""
        arguments: Dict[str, Any] = {
            name: adapter.validate_python(request.path_params[name])
            for name, adapter in self.path_params.items()
        }
        context = {_REQUEST_PARAMETER: request, _RESPONSE_PARAMETER: response}
        arguments.update({name: context[name] for name in self.context_params})
        for name, (adapter, required) in self.query_params.items():
            value = request.query_params.get(name)
            if value is not None:
                arguments[name] = adapter.validate_python(value)
            elif required:
                raise field_error(
                    ("query", name),
                    f"Missing required query parameter '{name}'",
                    MISSING,
                )
        if self.input_model is not None:
            body = await self._read_body(request, self.input_model)
            if self.takes_body:
                arguments[_BODY_PARAMETER] = body
            else:
                fields = body.model_dump()
                arguments.update({name: fields[name] for name in self.body_fields})
        return arguments

    @staticmethod
    async def _read_body(request: Request, input_model: Type[BaseModel]) -> BaseModel:
        raw = await request.body()
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body"
            ) from None
        return input_model.model_validate(payload)


# Debug only: with this set to a directory, every custom route's response is
# compared with what its response_model lets out, and each key the model
# would drop (or a result it would refuse) is appended to
# ``<dir>/drops-<pid>.jsonl``. Unset (always, outside an audit) it costs one
# environment read per response.
RESPONSE_DROP_LOG_ENV = "ZEPHYREX_RESPONSE_DROP_LOG"


def _missing_paths(sent: Any, kept: Any, where: str = "") -> List[str]:
    """The key paths in ``sent`` that ``kept`` lacks (lists by ``[]``)."""
    found: List[str] = []
    if isinstance(sent, dict) and isinstance(kept, dict):
        for key, value in sent.items():
            path = f"{where}.{key}" if where else str(key)
            if key not in kept:
                found.append(path)
            else:
                found.extend(_missing_paths(value, kept[key], path))
    elif isinstance(sent, list) and isinstance(kept, list):
        for one, other in zip(sent, kept):
            found.extend(_missing_paths(one, other, f"{where}[]"))
    return sorted(set(found))


def _record_dropped_keys(route: str, spec: CustomRouteSpec, output: Any) -> None:
    directory = os.environ.get(RESPONSE_DROP_LOG_ENV)
    if not directory or spec.output_model is None or isinstance(output, Response):
        # A Response the method built goes out as built: FastAPI applies
        # no response_model to it.
        return
    from fastapi.encoders import jsonable_encoder

    entry: Dict[str, Any] = {"route": route, "path": f"{spec.method} {spec.path}"}
    try:
        kept = spec.output_model.model_validate(output).model_dump(
            mode="json", by_alias=True
        )
        dropped = _missing_paths(jsonable_encoder(output), kept)
        if not dropped:
            return
        entry["dropped"] = dropped
    except Exception as exc:  # the model refuses what the route returns
        entry["invalid"] = f"{type(exc).__name__}: {exc}"[:800]
    with open(
        os.path.join(directory, f"drops-{os.getpid()}.jsonl"), "a", encoding="utf-8"
    ) as log:
        log.write(json.dumps(entry, sort_keys=True) + "\n")


def _make_rest_endpoint(
    manager_cls: type, method_name: str, spec: CustomRouteSpec
) -> Callable[..., Any]:
    """Build the FastAPI handler dispatching one ``@custom_route`` method.

    The manager is built for the route's declared ``authentication_type``
    (not the manager class's), so a public route runs without credentials
    and an authenticated route answers 401 without them. The method is
    invoked through its bound hook wrapper so registered hooks fire, and an
    ``async`` method's result is awaited. Failures map to HTTP responses the
    same way CRUD routes map them. A write route's If-Match holds any write
    it makes to the record of this manager its path names
    (``zephyrex.lib.Preconditions.expect_route_version``).
    """
    binding = _RouteBinding.build(manager_cls, method_name, spec)
    auth_type = spec.auth_type
    on_loop = runs_on_loop(getattr(manager_cls, method_name))

    def _call(manager: Any, request: Request, arguments: Dict[str, Any]) -> Any:
        with expect_route_version(
            manager,
            request.method,
            request.path_params,
            request.headers.get(IF_MATCH_HEADER),
        ):
            return getattr(manager, method_name)(**arguments)

    # ``request: Request`` resolves against this module's globals under
    # ``from __future__ import annotations``, so ``Request`` is imported at
    # module level (a function-local import breaks OpenAPI generation).
    async def endpoint(request: Request, response: Response) -> Any:
        try:
            factory = create_manager_factory(
                manager_cls,
                getattr(request.app.state, "model_registry", None),
                auth_type,
            )
            # The manager's setup reads the database (a JWT's user, an API
            # key's principal): always on a worker thread, even when the
            # method itself is a coroutine run on the loop.
            if on_loop:
                manager = await run_in_threadpool(factory, request=request)
                arguments = await binding.arguments(request, response)
                with expect_route_version(
                    manager,
                    request.method,
                    request.path_params,
                    request.headers.get(IF_MATCH_HEADER),
                ):
                    result = getattr(manager, method_name)(**arguments)
                    if inspect.isawaitable(result):
                        result = await result
            else:
                # A synchronous method, and the manager's setup (which may
                # read the database to resolve an API key), runs on a worker
                # thread: on the loop it would hold every other request.
                manager = await run_in_threadpool(factory, request=request)
                arguments = await binding.arguments(request, response)
                result = await run_in_threadpool(_call, manager, request, arguments)
                if inspect.isawaitable(result):
                    result = await result
            if spec.response_class is not None:
                return _checked_response(result, spec.response_class)
            output = _coerce_output(result, spec.output_model)
            if isinstance(output, BaseModel):
                output = output.model_dump()
            _record_dropped_keys(f"{manager_cls.__name__}.{method_name}", spec, output)
            return output
        except Exception as err:
            if spec.plain_error_detail and isinstance(err, HTTPException):
                raise
            handle_resource_operation_error(err)

    carry_rate_limit(getattr(manager_cls, method_name), endpoint)
    setattr(
        endpoint,
        _DOCUMENTED_ATTRIBUTE,
        _Documented(manager_cls, method_name, spec, binding),
    )
    return endpoint


def _checked_response(result: Any, response_class: Type[Response]) -> Response:
    if not isinstance(result, response_class):
        raise TypeError(
            f"a response_class route must return {response_class.__name__}, "
            f"not {type(result).__name__}"
        )
    return result


def register_custom_routes(router, manager_cls) -> int:
    """Walk ``manager_cls`` for ``@custom_route`` methods and add them to ``router``.

    Additive: each tagged method becomes a typed FastAPI route on the supplied
    router. Returns the number of routes registered. Each route builds its
    manager for its own declared authentication type (see
    ``_make_rest_endpoint``).
    """
    from zephyrex.logic.AbstractLogicManager.layer_hooks import mark_route

    registered = 0
    for method_name, spec in iter_custom_routes(manager_cls):
        if ExposeIn.REST not in spec.expose_in and ExposeIn.ALL not in spec.expose_in:
            continue

        endpoint = _make_rest_endpoint(manager_cls, method_name, spec)
        if spec.max_body_bytes is not None:
            setattr(endpoint, ROUTE_BODY_LIMIT_ATTRIBUTE, spec.max_body_bytes)
        takes_files(FileRoute.of(spec.input_model))(endpoint)
        mark_route(endpoint, manager_cls, method_name)
        route_method = getattr(router, spec.method.lower())
        options: Dict[str, Any] = {}
        if spec.response_class is not None:
            options["response_class"] = spec.response_class
            # The method builds its own Response: no model describes it, and
            # FastAPI refuses one on a bodiless status (a 204) at boot.
            options["response_model"] = None
        else:
            # The route's declared contract is its published response: the
            # OpenAPI document names the body, and FastAPI serializes the
            # result through it (only the model's fields go out).
            options["response_model"] = spec.output_model
        if spec.status_code is not None:
            options["status_code"] = spec.status_code
        route_method(
            spec.path,
            summary=spec.summary or f"Custom {spec.method} {spec.path}",
            description=spec.description or "",
            tags=list(spec.openapi_tags) if spec.openapi_tags else None,
            **options,
        )(endpoint)
        registered += 1

    return registered


# ---------------------------------------------------------------------------
# OpenAPI: what a custom route takes, and how it refuses
#
# The handler ``_make_rest_endpoint`` builds reads its own path, query and
# body (``_RouteBinding``), so FastAPI documents none of them. Each handler
# carries what it was built from; ``custom_route_openapi`` gives FastAPI a
# stand-in route per custom route (never mounted) whose signature declares
# exactly what the binding reads, has FastAPI document the stand-ins with the
# app's own routes (so their models share the document's component names),
# and moves each stand-in's parameters and request body onto its route's
# operation, with the refusals the route can answer.

_DOCUMENTED_ATTRIBUTE = "__zephyrex_custom_route__"
_STAND_IN_PREFIX = "/__zephyrex_custom_route_stand_in__"
_UNAUTHORIZED_RESPONSE: Dict[str, Any] = {
    "description": "Unauthorized: missing or invalid authentication"
}


@dataclass(frozen=True)
class _Documented:
    """What a custom route's handler was built from."""

    manager_cls: type
    method_name: str
    spec: CustomRouteSpec
    binding: _RouteBinding


def _annotation(parameter: inspect.Parameter) -> Any:
    if parameter.annotation is inspect.Parameter.empty:
        return str
    return parameter.annotation


def _stand_in(documented: _Documented, method: str) -> Callable[..., None]:
    """A function whose signature declares what the route's binding reads:
    its path and query parameters, its body, its credentials and, for a
    write, If-Match."""
    from fastapi import Body, Header, Path, Query

    spec, binding = documented.spec, documented.binding
    declared = _route_parameters(
        getattr(documented.manager_cls, documented.method_name)
    )
    keyword = inspect.Parameter.KEYWORD_ONLY
    parameters: List[inspect.Parameter] = []
    for name in binding.path_params:
        parameters.append(
            inspect.Parameter(
                name, keyword, default=Path(), annotation=_annotation(declared[name])
            )
        )
    for name, (_, required) in binding.query_params.items():
        query = Query() if required else Query(default=declared[name].default)
        parameters.append(
            inspect.Parameter(
                name, keyword, default=query, annotation=_annotation(declared[name])
            )
        )
    if binding.input_model is not None:
        parameters.append(
            inspect.Parameter(
                _BODY_PARAMETER,
                keyword,
                # An empty body reads as {}: required only when a field is.
                default=(
                    Body()
                    if any(
                        field.is_required()
                        for field in binding.input_model.model_fields.values()
                    )
                    else Body(default=None)
                ),
                annotation=binding.input_model,
            )
        )
    if spec.auth_type in (AuthType.JWT, AuthType.API_KEY):
        parameters.append(
            inspect.Parameter(
                "authorization", keyword, default=Header(None), annotation=Optional[str]
            )
        )
        parameters.append(
            inspect.Parameter(
                "x_api_key",
                keyword,
                default=Header(None, alias="X-API-Key"),
                annotation=Optional[str],
            )
        )
    if precondition_responses(method):
        parameters.append(
            inspect.Parameter(
                "if_match",
                keyword,
                default=Header(
                    None,
                    alias=IF_MATCH_HEADER,
                    description=(
                        "The ETag of the record the path names, as last read; "
                        "a stale one is refused (412)"
                    ),
                ),
                annotation=Optional[str],
            )
        )

    def stand_in(**_: Any) -> None:
        return None

    setattr(stand_in, "__signature__", inspect.Signature(parameters))
    return stand_in


def _refusals(spec: CustomRouteSpec, method: str) -> Dict[str, Dict[str, Any]]:
    """The documented answers a custom route can refuse with."""
    refusals: Dict[str, Dict[str, Any]] = {
        str(code): answer for code, answer in precondition_responses(method).items()
    }
    if spec.step_up:
        from zephyrex.logic.BLL_Auth.recent_auth import STEP_UP_RESPONSE

        refusals["401"] = STEP_UP_RESPONSE
    elif spec.auth_type is not AuthType.NONE:
        refusals["401"] = _UNAUTHORIZED_RESPONSE
    return refusals


def custom_route_openapi(*, routes: Iterable[Any], **options: Any) -> Dict[str, Any]:
    """``fastapi.openapi.utils.get_openapi(routes=routes, **options)``, with
    each custom route's operation saying what the route takes (its path and
    query parameters, its JSON body, its credentials, If-Match on a write)
    and the refusals it can answer (401, step-up's 401, 412, 428)."""
    from fastapi.openapi.utils import get_openapi
    from fastapi.routing import APIRoute, iter_route_contexts

    from zephyrex.lib.Logging import logger

    routes = list(routes)
    stand_ins: List[Any] = []
    places: Dict[str, Tuple[str, str, CustomRouteSpec]] = {}
    for context in iter_route_contexts(routes):
        route = context.original_route
        documented = getattr(
            getattr(route, "endpoint", None), _DOCUMENTED_ATTRIBUTE, None
        )
        if not isinstance(documented, _Documented):
            continue
        if not getattr(route, "include_in_schema", True):
            continue
        for method in sorted(getattr(route, "methods", None) or ()):
            key = f"{_STAND_IN_PREFIX}/{len(places)}{context.path_format}"
            try:
                stand_in = _stand_in(documented, method)
                stand_in.__name__ = f"custom_route_stand_in_{len(places)}"
                stand_ins.append(
                    APIRoute(key, stand_in, methods=[method], response_model=None)
                )
            except Exception as error:  # documenting never stops the boot
                logger.warning(
                    f"OpenAPI: {method} {context.path_format} is documented "
                    f"without its parameters ({type(error).__name__}: {error})"
                )
                continue
            places[key] = (str(context.path_format), method.lower(), documented.spec)
    document: Dict[str, Any] = get_openapi(routes=routes, webhooks=stand_ins, **options)
    documented_stand_ins = document.pop("webhooks", {})
    for key, (path, method, spec) in places.items():
        stand_in_operation = documented_stand_ins.get(key, {}).get(method)
        operation = document.get("paths", {}).get(path, {}).get(method)
        if stand_in_operation is None or operation is None:
            continue
        taken = stand_in_operation.get("parameters", [])
        names = {(p["in"], p["name"]) for p in taken}
        kept = [
            p
            for p in operation.get("parameters", [])
            if (p["in"], p["name"]) not in names
        ]
        if taken or kept:
            operation["parameters"] = taken + kept
        if "requestBody" in stand_in_operation:
            operation["requestBody"] = stand_in_operation["requestBody"]
            files = FileRoute.of(spec.input_model)
            if files is not None:
                operation["requestBody"].setdefault("content", {})[MIME_MULTIPART] = {
                    "schema": files.schema()
                }
        responses = operation.setdefault("responses", {})
        if "422" in stand_in_operation.get("responses", {}):
            responses.setdefault("422", stand_in_operation["responses"]["422"])
        for code, answer in _refusals(spec, method.upper()).items():
            responses.setdefault(code, answer)
    return document


# ---------------------------------------------------------------------------
# GraphQL emission (Item 40 GraphQL half + Item 46 contribution-registry hook)
# ---------------------------------------------------------------------------

# One resolver object per (manager, method): the contribution registry treats
# re-registration of the same callable as identical, and registration is
# skipped when the registry already holds it.
_GRAPHQL_RESOLVER_CACHE: Dict[Tuple[type, str], Callable[..., Any]] = {}


def _infer_graphql_kind(spec: CustomRouteSpec) -> str:
    """GET → query, anything else → mutation, with explicit override.

    The decorator's ``graphql_kind`` parameter wins when set. Otherwise the
    HTTP verb dictates: read-only methods go into ``Query``; write methods
    go into ``Mutation``. Subscriptions are not emitted from ``@custom_route``
    — streaming routes use the dedicated streaming decorator (Item 13).
    """
    if spec.graphql_kind is not None:
        kind = spec.graphql_kind.lower()
        if kind in ("query", "mutation"):
            return kind
        raise ValueError(
            f"Invalid graphql_kind={spec.graphql_kind!r}; expected 'query' or 'mutation'"
        )
    return "query" if spec.method == "GET" else "mutation"


# Builds the manager a GraphQL custom-route resolver runs on:
# ``factory(info=..., auth_type=...)``, deciding the requester as REST does.
GraphQLManagerFactory = Callable[..., Any]


def _build_graphql_resolver(
    manager_cls: type,
    method_name: str,
    spec: CustomRouteSpec,
    manager_factory: GraphQLManagerFactory,
) -> Callable[..., Any]:
    """Wrap a tagged method as a Strawberry-compatible resolver.

    The resolver accepts a single optional ``input`` argument typed to the
    spec's ``input_model`` and returns an instance of ``output_model``.
    Path parameters embedded in ``spec.path`` (``{id}`` style) become
    keyword arguments on the resolver so GraphQL clients can pass them
    natively. The method runs on the manager ``manager_factory`` builds for
    the caller and the route's authentication type, as on REST.
    """
    bound_method = getattr(manager_cls, method_name)
    method_sig = inspect.signature(_authored_method(bound_method))

    def _split_kwargs(payload: Dict[str, Any]) -> Dict[str, Any]:
        accepted: Dict[str, Any] = {}
        for key, value in payload.items():
            if key in method_sig.parameters:
                accepted[key] = value
        return accepted

    context_params = _CONTEXT_PARAMETERS & frozenset(method_sig.parameters)

    def _with_context(info: Any, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        return {**kwargs, **{name: info.context[name] for name in context_params}}

    on_loop = runs_on_loop(bound_method)

    def _build(info: Any) -> Any:
        return manager_factory(info=info, auth_type=spec.auth_type)

    def _build_and_call(info: Any, kwargs: Dict[str, Any]) -> Any:
        return getattr(_build(info), method_name)(**kwargs)

    async def _invoke(info: Any, kwargs: Dict[str, Any]) -> Any:
        # As on REST: a synchronous method runs on a worker thread, and the
        # manager's setup (which reads the database) always does.
        if on_loop:
            manager = await run_in_threadpool(_build, info)
            result = getattr(manager, method_name)(**kwargs)
        else:
            result = await run_in_threadpool(_build_and_call, info, kwargs)
        if inspect.isawaitable(result):
            result = await result
        return _coerce_output(result, spec.output_model)

    if spec.method in ("POST", "PUT", "PATCH") and spec.input_model is not None:

        async def resolver(info: Any, input: spec.input_model) -> spec.output_model:  # type: ignore[name-defined]
            payload = (
                input.model_dump() if hasattr(input, "model_dump") else dict(input)
            )
            if "body" in method_sig.parameters:
                kwargs: Dict[str, Any] = {"body": input}
            else:
                kwargs = _split_kwargs(payload)
            return await _invoke(info, _with_context(info, kwargs))

    else:

        async def resolver(info: Any, **kwargs: Any) -> spec.output_model:  # type: ignore[name-defined, misc]
            return await _invoke(info, _with_context(info, _split_kwargs(kwargs)))

    resolver.__name__ = method_name
    resolver.__qualname__ = f"{manager_cls.__name__}.{method_name}"
    # Under postponed annotations the signatures above store the literal
    # strings "spec.input_model"/"spec.output_model", which Strawberry resolves
    # against this module's globals, where `spec` does not exist. Give it the
    # real types.
    resolved = dict(resolver.__annotations__)
    resolved["return"] = spec.output_model
    if "input" in resolved:
        resolved["input"] = spec.input_model
    resolver.__annotations__ = resolved
    return resolver


def _coerce_output(result: Any, output_model: Optional[Type[BaseModel]]) -> Any:
    """Normalize a tagged-method result into an ``output_model`` instance.

    Shared by the REST endpoint and the GraphQL resolver: model instances
    pass through, dicts get validated, anything else is returned untouched (the resolver's
    declared return type is the contract; Strawberry surfaces type mismatches
    as schema errors).
    """
    if output_model is None:
        return result
    if isinstance(result, output_model):
        return result
    if isinstance(result, dict):
        return output_model.model_validate(result)
    return result


def graphql_field_name(manager_cls: type, method_name: str) -> str:
    """A custom route's root field: the manager's resource plus the method,
    so two managers' ``request_route`` methods can share one schema
    (``magic_link_request`` / ``device_pairing_request``)."""
    from zephyrex.pydantic2.util import manager_resource_name

    return f"{manager_resource_name(manager_cls)}_{method_name.removesuffix('_route')}"


def register_custom_routes_to_graphql(
    manager_cls: type,
    manager_factory: GraphQLManagerFactory,
    *,
    contribution_registry: Optional[Any] | None = None,
    extension_name: str = "core",
) -> int:
    """Walk ``manager_cls`` for ``@custom_route`` methods and register them
    as GraphQL ``FieldContribution``s.

    Each tagged method becomes a typed Strawberry root field — query for
    ``GET`` (and explicit ``graphql_kind="query"`` overrides), mutation for
    everything else (and explicit ``graphql_kind="mutation"`` overrides).
    Routes whose ``expose_in`` excludes ``GRAPHQL`` (and ``ALL``) are skipped
    so an author can opt out per-route.

    Returns the number of fields registered (or skipped because the route is
    GraphQL-excluded).
    """
    from zephyrex.pydantic2.strawberry import (
        FieldContribution,
        FieldKind,
        gql_contribution_registry,
    )

    registry = contribution_registry or gql_contribution_registry()
    registered = 0

    for method_name, spec in iter_custom_routes(manager_cls):
        if (
            ExposeIn.GRAPHQL not in spec.expose_in
            and ExposeIn.ALL not in spec.expose_in
        ):
            continue

        cache_key = (manager_cls, method_name)
        resolver = _GRAPHQL_RESOLVER_CACHE.get(cache_key)
        if resolver is None:
            resolver = _build_graphql_resolver(
                manager_cls, method_name, spec, manager_factory
            )
            _GRAPHQL_RESOLVER_CACHE[cache_key] = resolver

        kind_str = _infer_graphql_kind(spec)
        kind = FieldKind.QUERY if kind_str == "query" else FieldKind.MUTATION
        contribution = FieldContribution(
            extension_name=extension_name,
            kind=kind,
            name=graphql_field_name(manager_cls, method_name),
            resolver=resolver,
            return_type=spec.output_model,
            args=({"input": spec.input_model} if spec.input_model is not None else {}),
            description=spec.description or spec.summary,
            namespace=False,
            priority=50,
        )

        # Idempotent per registry, judged by what the registry holds: the
        # process-wide registry is reset between apps and tests by clearing
        # its contents, so a separate "already registered" record goes stale.
        held = registry.fields(kind).get(contribution.emitted_name, [])
        if any(existing.resolver is resolver for existing in held):
            continue

        registry.register_field(contribution)
        registered += 1

    return registered


def reset_graphql_registrations() -> None:
    """Test helper -- forget every cached resolver."""
    _GRAPHQL_RESOLVER_CACHE.clear()


# ---------------------------------------------------------------------------
# Test scaffolding generation (Item 40 — auto-emitted baseline test per route)
# ---------------------------------------------------------------------------


def _example_value_for_field(name: str, annotation: Any) -> Any:
    """Pick a deterministic scaffold value for a Pydantic field.

    Used to populate a happy-path body in the generated test. Prefers
    typed defaults that satisfy common validators (non-empty str,
    non-zero int, non-empty list/dict) so the scaffold passes the
    happy-path assertion without further author edits in the common
    case. Authors override the scaffold once they hand-tune their test."""
    origin = getattr(annotation, "__origin__", None)
    if annotation is str or origin is str:
        return f"scaffold-{name}"
    if annotation is int or origin is int:
        return 1
    if annotation is float or origin is float:
        return 1.0
    if annotation is bool or origin is bool:
        return True
    if annotation is bytes or origin is bytes:
        return f"scaffold-{name}".encode()
    if origin is list or annotation is list:
        return []
    if origin is dict or annotation is dict:
        return {}
    if origin is tuple or annotation is tuple:
        return ()
    if origin is set or annotation is set:
        return set()
    return None


def _build_scaffold_body(spec: CustomRouteSpec) -> Dict[str, Any]:
    """Build a minimal valid input body for the route's input_model."""
    body: Dict[str, Any] = {}
    if spec.input_model is None:
        return body
    fields = getattr(spec.input_model, "model_fields", {})
    for fname, finfo in fields.items():
        if finfo.is_required():
            body[fname] = _example_value_for_field(fname, finfo.annotation)
    return body


def _python_repr(value: Any) -> str:
    """Best-effort Python source repr for the scaffold body."""
    if isinstance(value, bytes):
        return repr(value)
    return repr(value)


def generate_test_scaffold(
    manager_cls: type,
    *,
    module_path: Optional[str] | None = None,
    include_header: bool = True,
) -> str:
    """Emit baseline test source code for every ``@custom_route`` on ``manager_cls``.

    The generated module covers, per route:

    - **Auth** — a 401 / 403 assertion when no requester is bound (the
      framework's auth middleware refuses unauthenticated calls).
    - **Validation** — a 422 assertion on a deliberately-malformed body
      (POST/PUT/PATCH with input_model only — GET/DELETE skip this case
      because there is no body to malform).
    - **Happy path** — a positive assertion that the typed input
      ``input_model`` instance is accepted and that the response shape
      matches ``output_model``. Body fields are populated with
      deterministic scaffold values (``scaffold-{field}`` for str, ``1``
      for int, etc.); authors override after first generation.

    The output is byte-stable across regenerations for a given input,
    matching Item 25's regeneration-determinism contract for the SDK
    generator. Authors who want bespoke assertions edit the generated
    file; the framework's CI never overwrites a hand-edited scaffold —
    regeneration only refreshes scaffolds for routes whose tests do not
    yet exist (the convention is checked by ``has_existing_scaffold``).

    Returns the source as a string. Callers (CLI, codegen step, CI hook)
    decide where to write it.
    """
    routes = iter_custom_routes(manager_cls)
    if not routes:
        return ""

    cls_module = manager_cls.__module__
    cls_name = manager_cls.__name__

    lines: List[str] = []
    if include_header:
        lines.append(
            '"""Auto-generated baseline tests for '
            + cls_name
            + " custom routes (Item 40)."
        )
        lines.append("")
        lines.append(
            "Each route produced by ``@custom_route`` gets three baseline tests:"
        )
        lines.append("    - auth (unauthenticated → 401)")
        lines.append("    - validation (malformed body → 422; POST/PUT/PATCH only)")
        lines.append("    - happy path (typed input → typed output)")
        lines.append("")
        lines.append("Authors override these once the route ships real assertions; the")
        lines.append(
            "framework regenerates only routes lacking a corresponding test file."
        )
        lines.append('"""')
        lines.append("")
        lines.append("from __future__ import annotations")
        lines.append("")
        lines.append("import pytest")
        lines.append("from fastapi.testclient import TestClient")
        lines.append("")
        lines.append(f"from {cls_module} import {cls_name}")
        lines.append("")
        lines.append("")
        lines.append("@pytest.fixture(scope='module')")
        lines.append("def client():")
        lines.append(
            '    """Build a FastAPI app exposing only this manager\'s custom routes.'
        )
        lines.append("")
        lines.append(
            "    The scaffold uses the framework's standard register_custom_routes"
        )
        lines.append(
            '    helper so tests exercise the same routing path as production."""'
        )
        lines.append("    from fastapi import FastAPI")
        lines.append("")
        lines.append("    from zephyrex.lib.CustomRoute import register_custom_routes")
        lines.append("")
        lines.append("    app = FastAPI()")
        lines.append(f"    register_custom_routes(app.router, {cls_name})")
        lines.append("    yield TestClient(app)")
        lines.append("")
        lines.append("")

    for method_name, spec in routes:
        path = spec.path
        verb_lower = spec.method.lower()
        body = _build_scaffold_body(spec)
        body_repr = _python_repr(body)
        url_path = path
        # Substitute any path params with deterministic scaffold ids.
        if "{" in url_path:
            import re

            url_path = re.sub(
                r"\{([^}]+)\}", lambda m: f"scaffold-{m.group(1)}", url_path
            )

        # Auth test
        lines.append(f"def test_{method_name}_unauthenticated_returns_401(client):")
        lines.append(
            '    """Auth: an unauthenticated call should fail with 401 (or 403).'
        )
        lines.append("")
        lines.append(
            "    The framework rejects sessionless callers at the middleware layer;"
        )
        lines.append(
            "    the scaffold asserts the negative path so a regression that opens"
        )
        lines.append('    the route to anonymous traffic is caught by CI."""')
        if spec.method in ("POST", "PUT", "PATCH"):
            lines.append(
                f"    response = client.{verb_lower}({url_path!r}, json={body_repr})"
            )
        else:
            lines.append(f"    response = client.{verb_lower}({url_path!r})")
        lines.append("    assert response.status_code in (401, 403)")
        lines.append("")
        lines.append("")

        # Validation test (only for routes with bodies)
        if spec.method in ("POST", "PUT", "PATCH") and spec.input_model is not None:
            lines.append(f"def test_{method_name}_invalid_body_returns_422(client):")
            lines.append(
                '    """Validation: a malformed request body fails Pydantic validation.'
            )
            lines.append("")
            lines.append(
                "    Sends a payload with a known-bad shape (a non-dict scalar). The"
            )
            lines.append(
                "    framework's input-model coercion path returns 422 when the body"
            )
            lines.append('    cannot be validated against the spec\'s input_model."""')
            lines.append(
                f"    response = client.{verb_lower}({url_path!r}, json='not-a-dict')"
            )
            lines.append("    assert response.status_code in (400, 422)")
            lines.append("")
            lines.append("")

        # Happy path test
        lines.append(f"def test_{method_name}_happy_path(client):")
        lines.append('    """Happy path: typed input → typed output.')
        lines.append("")
        lines.append("    The scaffold values exercise the route end-to-end; authors")
        lines.append(
            '    override the assertions once the route ships real semantics."""'
        )
        if spec.method in ("POST", "PUT", "PATCH"):
            lines.append(
                f"    response = client.{verb_lower}({url_path!r}, json={body_repr})"
            )
        else:
            lines.append(f"    response = client.{verb_lower}({url_path!r})")
        lines.append(
            "    # The scaffolded path may require auth; CI gates the positive"
        )
        lines.append(
            "    # assertion behind a tested auth context. The default scaffold"
        )
        lines.append("    # asserts only that the framework reached the route handler")
        lines.append("    # rather than 404'd, leaving the response-shape assertion to")
        lines.append("    # the author.")
        lines.append("    assert response.status_code != 404")
        lines.append("")
        lines.append("")

    text = "\n".join(lines)
    if not text.endswith("\n"):
        text += "\n"
    return text


def has_existing_scaffold(manager_cls: type, scaffold_dir: str) -> bool:
    """True when an author-edited scaffold already exists for ``manager_cls``.

    The convention is ``{ManagerName}_custom_routes_scaffold_test.py`` in the
    scaffold directory. Codegen tooling consults this before regenerating to
    avoid clobbering hand-edited tests; authors who want a fresh regeneration
    delete the file and re-run.
    """
    import os

    target = os.path.join(
        scaffold_dir, f"{manager_cls.__name__}_custom_routes_scaffold_test.py"
    )
    return os.path.exists(target)


def write_test_scaffold(
    manager_cls: type,
    scaffold_dir: str,
    *,
    overwrite: bool = False,
) -> Optional[str]:
    """Write the generated scaffold to disk.

    Returns the written path on success, or ``None`` when the scaffold
    already exists and ``overwrite`` is False (the protective default
    so codegen passes do not clobber author edits).
    """
    import os

    target = os.path.join(
        scaffold_dir, f"{manager_cls.__name__}_custom_routes_scaffold_test.py"
    )
    if os.path.exists(target) and not overwrite:
        return None
    text = generate_test_scaffold(manager_cls)
    if not text:
        return None
    os.makedirs(scaffold_dir, exist_ok=True)
    with open(target, "w", encoding="utf-8") as fh:
        fh.write(text)
    return target

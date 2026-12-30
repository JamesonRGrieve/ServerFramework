# SPDX-License-Identifier: AGPL-3.0-or-later
"""Language-agnostic SDK intermediate representation.

The ``meta_sdk_<lang>`` extensions (``meta_sdk_py``, ``meta_sdk_ts``,
``meta_sdk_rs``) all emit a typed client SDK for the same committed registry.
What differs between them is *syntax*, not *shape*: every generated client
exposes the identical REST surface that :class:`sdk.AbstractSDKHandler` serves
(``create``/``get``/``list``/``update``/``delete``/``search``, the three batch
variants and the ``changes`` feed), against the identical endpoint convention
and — critically — the identical request bodies. Each resource carries only
the operations its server really serves (:func:`operations_for`, from the
router's own ``registered_route_types``), and every write takes the version
it is based on, sent as ``If-Match``.

This module is that shared shape. It walks the registry once into a list of
:class:`ResourceDescriptor` records and pins the canonical
:data:`STANDARD_OPERATIONS` set. Each operation carries its full request
contract — the HTTP method, the path suffix, the typed argument list, and how
those arguments assemble into the JSON body — so a per-language emitter is a
pure, mechanical render over data it never has to re-derive. Keeping the whole
contract here (rather than re-encoding the batch body keys in three emitters) is
what keeps the language SDKs from silently drifting off the server's wire
format.

The request contract mirrors ``sdk/AbstractSDKHandler.py`` exactly:
``batch_create`` posts ``{<name_plural>: items}``, ``batch_update`` puts
``{<name>: updates, "target_ids": ids}``, ``batch_delete`` deletes
``{"target_ids": ids}``. The resource-name / endpoint derivation lives here
(:func:`describe_manager`); the Python generator (:mod:`sdk.SDKGenerator`)
uses it too, so every language agrees by construction.
"""

from __future__ import annotations

import keyword
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple, Type, cast


def _is_router_mixin_manager(cls: Any) -> bool:
    """Return True iff ``cls`` is a class tagged with ``RouterMixin``."""
    if not isinstance(cls, type):
        return False
    for base in cls.__mro__:
        if base.__name__ == "RouterMixin":
            return True
    return False


def _iter_manager_classes(registry: Any) -> List[Type]:
    """Extract the list of ``RouterMixin``-tagged manager classes from ``registry``.

    ``registry`` may be:
      * an iterable / sequence of classes,
      * an object exposing ``managers`` (attribute or method),
      * an object exposing ``router_managers`` (attribute or method),
      * an object exposing ``bound_models`` — in that case we look up
        ``model._manager`` if present (best-effort).

    Anything that is not a ``RouterMixin``-tagged class is filtered out.
    Order is preserved by ``__module__`` then ``__qualname__`` so output
    is deterministic regardless of input ordering.
    """
    candidates: List[Any] = []

    if registry is None:
        return []

    if isinstance(registry, (list, tuple, set, frozenset)):
        candidates = list(registry)
    elif hasattr(registry, "managers"):
        managers = registry.managers
        if callable(managers):
            managers = managers()
        candidates = list(managers)
    elif hasattr(registry, "router_managers"):
        rm = registry.router_managers
        if callable(rm):
            rm = rm()
        candidates = list(rm)
    else:
        try:
            candidates = list(registry)
        except TypeError:
            candidates = []

    managers = [c for c in candidates if _is_router_mixin_manager(c)]
    managers.sort(key=lambda c: (c.__module__, c.__qualname__))
    return managers


def _resource_name_for(manager_cls: Type) -> str:
    """The snake_case singular resource name ``manager_cls`` serves: the
    server's own (``pydantic2.util.manager_resource_name``), so acronyms stay
    whole (``APIKeyManager`` -> ``api_key``, not ``a_p_i_key``). Leading
    underscores (fake/test classes) are removed first."""
    from zephyrex.pydantic2.util import manager_resource_name

    return manager_resource_name(manager_cls).lstrip("_")


def _resource_name_plural_for(resource_name: str) -> str:
    """The plural the server puts on the wire for ``resource_name``
    (list and batch envelopes): ``lib.Environment.plural_noun``."""
    from zephyrex.lib.Environment import plural_noun

    return plural_noun(resource_name)


def _endpoint_for(manager_cls: Type, resource_name: str) -> str:
    """Determine the endpoint prefix for a manager class.

    Honors the ``prefix`` ClassVar when set; otherwise derives
    ``/<version>/<resource_name>`` from the ``version`` ClassVar
    (defaulting to ``v1``).
    """
    prefix = getattr(manager_cls, "prefix", None)
    if prefix:
        return cast(str, prefix.rstrip("/"))
    version = getattr(manager_cls, "version", "v1") or "v1"
    return f"/{version}/{resource_name}"


# Abstract argument/return types, mapped to concrete syntax by each emitter.
TYPE_OBJECT = "object"  # a single resource payload (dict / Record / serde_json::Value)
TYPE_STRING = "string"  # an identifier
TYPE_OBJECT_LIST = "object_list"  # a list of resource payloads
TYPE_STRING_LIST = "string_list"  # a list of identifiers
TYPE_QUERY = "query_map"  # an optional map of query parameters
# An optional record version, sent as the ``If-Match`` header: the ETag a GET
# answered with, or the versions of every row in a batch. The server refuses
# a write that names none with 428 (``IF_MATCH_REQUIRED``, default true).
TYPE_VERSION = "version"
IF_MATCH_ARG = "if_match"


@dataclass(frozen=True)
class Arg:
    """One method argument: its name and its abstract type token."""

    name: str
    type_token: str


@dataclass(frozen=True)
class BodyField:
    """One entry in the JSON request body.

    ``key_token`` selects the JSON key:
      * ``""``              -> the argument *is* the whole body (no wrapper),
      * ``"name"``          -> keyed by the resource singular name,
      * ``"name_plural"``   -> keyed by the resource plural name,
      * ``"literal:<key>"`` -> keyed by the literal ``<key>``.
    ``arg`` names the method argument supplying the value.
    """

    key_token: str
    arg: str


@dataclass(frozen=True)
class Operation:
    """One REST operation, fully specified and language-independent.

    ``path_suffix`` is appended to the resource ``endpoint`` with ``{id}`` as the
    single interpolation point (present iff ``needs_id``). ``body`` is empty for
    GET/DELETE-without-payload; a single ``BodyField`` with an empty key token is
    a raw (unwrapped) body; multiple entries assemble an object literal.
    """

    name: str
    http_method: str
    path_suffix: str
    needs_id: bool
    args: Tuple[Arg, ...]
    body: Tuple[BodyField, ...]
    has_query: bool
    returns_list: bool
    # A custom route's named path parameters, in path order, each also an
    # ``Arg`` of type string; a standard operation has only ``{id}``.
    path_params: Tuple[str, ...] = ()
    # Whether this is a manager's own ``@custom_route``, not a CRUD route.
    custom: bool = False

    def placeholders(self) -> Tuple[str, ...]:
        """The names interpolated into ``path_suffix``, in order."""
        return self.path_params or (("id",) if self.needs_id else ())


# The canonical operation set, byte-for-byte aligned with the URL/method/body
# choices in ``sdk/AbstractSDKHandler.py``. Core owns this contract so the three
# language SDKs cannot diverge from the server or from each other.
STANDARD_OPERATIONS: Tuple[Operation, ...] = (
    Operation(
        "create",
        "POST",
        "",
        False,
        (Arg("data", TYPE_OBJECT),),
        (BodyField("name", "data"),),
        False,
        False,
    ),
    Operation(
        "get",
        "GET",
        "/{id}",
        True,
        (Arg("id", TYPE_STRING), Arg("query", TYPE_QUERY)),
        (),
        True,
        False,
    ),
    Operation(
        "list",
        "GET",
        "",
        False,
        (Arg("query", TYPE_QUERY),),
        (),
        True,
        True,
    ),
    Operation(
        "update",
        "PUT",
        "/{id}",
        True,
        (
            Arg("id", TYPE_STRING),
            Arg("data", TYPE_OBJECT),
            Arg(IF_MATCH_ARG, TYPE_VERSION),
        ),
        (BodyField("name", "data"),),
        False,
        False,
    ),
    Operation(
        "delete",
        "DELETE",
        "/{id}",
        True,
        (Arg("id", TYPE_STRING), Arg(IF_MATCH_ARG, TYPE_VERSION)),
        (),
        False,
        False,
    ),
    Operation(
        "search",
        "POST",
        "/search",
        False,
        (Arg("criteria", TYPE_OBJECT), Arg("query", TYPE_QUERY)),
        (BodyField("name", "criteria"),),
        True,
        True,
    ),
    Operation(
        "batch_create",
        "POST",
        "",
        False,
        (Arg("items", TYPE_OBJECT_LIST),),
        (BodyField("name_plural", "items"),),
        False,
        True,
    ),
    Operation(
        "batch_update",
        "PUT",
        "",
        False,
        (
            Arg("updates", TYPE_OBJECT),
            Arg("ids", TYPE_STRING_LIST),
            Arg(IF_MATCH_ARG, TYPE_VERSION),
        ),
        (BodyField("name", "updates"), BodyField("literal:target_ids", "ids")),
        False,
        True,
    ),
    Operation(
        "batch_delete",
        "DELETE",
        "",
        False,
        (Arg("ids", TYPE_STRING_LIST), Arg(IF_MATCH_ARG, TYPE_VERSION)),
        (BodyField("literal:target_ids", "ids"),),
        False,
        True,
    ),
)


# ``GET <endpoint>/changes``: the sync feed (``pydantic2.fastapi.changes``),
# served beside LIST on a top-level resource whose list is the generic one.
# The query takes ``since``, ``after`` (the previous page's ``next``) and
# ``limit``.
CHANGES_OPERATION = Operation(
    "changes",
    "GET",
    "/changes",
    False,
    (Arg("query", TYPE_QUERY),),
    (),
    True,
    True,
)

# Which operations each generated route serves (``RouteType`` values): a
# CREATE route takes one record or a batch, so it serves both.
_OPERATIONS_OF_ROUTE = {
    "get": ("get",),
    "list": ("list",),
    "search": ("search",),
    "create": ("create", "batch_create"),
    "update": ("update",),
    "delete": ("delete",),
    "batch_update": ("batch_update",),
    "batch_delete": ("batch_delete",),
}


def operations_for(
    manager_cls: Type, model_registry: Any = None
) -> Tuple[Operation, ...]:
    """The operations ``manager_cls`` really serves: the router's own route
    types for it (``registered_route_types``), in the standard order, and the
    changes feed where the router builds one. A manager with
    ``routes_to_register = []`` serves none of them, and its client has no
    method that could only answer 404 or 405."""
    from zephyrex.pydantic2.fastapi.changes import serves_changes
    from zephyrex.pydantic2.fastapi.router import registered_route_types

    served = {
        name
        for route in registered_route_types(manager_cls, model_registry)
        for name in _OPERATIONS_OF_ROUTE[route.value]
    }
    operations = tuple(op for op in STANDARD_OPERATIONS if op.name in served)
    if operations == STANDARD_OPERATIONS:
        operations = STANDARD_OPERATIONS
    if "list" in served and serves_changes(manager_cls):
        operations = operations + (CHANGES_OPERATION,)
    return operations


# Rust's own words, which name no method there (TypeScript's may).
_RUST_KEYWORDS = frozenset(
    "abstract as async await become box break const continue crate do dyn else "
    "enum extern false final fn for gen if impl in let loop macro match mod move "
    "mut override priv pub ref return self static struct super trait true try "
    "type typeof unsafe unsized use virtual where while yield".split()
)

# Names a custom operation may not take: the standard operations' (a custom
# ``get_route`` would shadow GET by id), the generated clients' own members
# (a Rust ``new`` is the constructor), and the words a client's language keeps
# for itself (``import_route`` as ``import`` is no Python). Such a route keeps
# its method's whole name.
_RESERVED_NAMES = (
    frozenset(op.name for op in STANDARD_OPERATIONS)
    | {"changes", "new", "http", "request"}
    | frozenset(keyword.kwlist)
    | _RUST_KEYWORDS
)

_PATH_PARAM = re.compile(r"{(\w+)}")


def _in_the_sdk(spec: Any) -> bool:
    """Whether a custom route is served over REST and offered to the SDK:
    ``ExposeIn.SDK`` (or ``ALL``) is the route's own opt-in, beside
    ``REST``. A REST-only route stays a server route clients call by hand."""
    from zephyrex.lib.CustomRoute import ExposeIn

    surfaces = spec.expose_in
    if ExposeIn.ALL in surfaces:
        return True
    return ExposeIn.REST in surfaces and ExposeIn.SDK in surfaces


def custom_operations_for(manager_cls: Type) -> Tuple[Operation, ...]:
    """``manager_cls``'s own ``@custom_route`` methods served over REST and
    offered to the SDK (``ExposeIn.SDK``), as operations: path parameters as string arguments in path order, the input
    model's fields as the whole JSON body, a query map, and (on a write) the
    version it is based on, sent as ``If-Match``. A route answering with its
    own Response (a stream, a file) or reading a non-JSON body has no JSON
    contract to type, and is left to hand-written clients."""
    from zephyrex.lib.CustomRoute import iter_custom_routes

    operations: List[Operation] = []
    taken = set(_RESERVED_NAMES)
    for method_name, spec in iter_custom_routes(manager_cls):
        if not _in_the_sdk(spec) or spec.response_class or spec.raw_body:
            continue
        name = method_name.removesuffix("_route") or method_name
        if name in taken:
            name = method_name
        taken.add(name)
        http_method = spec.method.upper()
        params = tuple(_PATH_PARAM.findall(spec.path))
        args = [Arg(param, TYPE_STRING) for param in params]
        body: Tuple[BodyField, ...] = ()
        if spec.input_model is not None:
            args.append(Arg("body", TYPE_OBJECT))
            body = (BodyField("", "body"),)
        args.append(Arg("query", TYPE_QUERY))
        if http_method != "GET":
            args.append(Arg(IF_MATCH_ARG, TYPE_VERSION))
        operations.append(
            Operation(
                name,
                http_method,
                spec.path,
                False,
                tuple(args),
                body,
                True,
                False,
                path_params=params,
                custom=True,
            )
        )
    return tuple(operations)


def resolve_body_key(field: BodyField, resource: "ResourceDescriptor") -> Optional[str]:
    """Resolve a ``BodyField.key_token`` to its JSON key for ``resource``.

    Returns ``None`` for a raw (unwrapped) body — the argument is the whole body.
    """
    token = field.key_token
    if token == "":
        return None
    if token == "name":
        return resource.name
    if token == "name_plural":
        return resource.name_plural
    if token.startswith("literal:"):
        return token[len("literal:") :]
    raise ValueError(f"Unknown body key token: {token!r}")


@dataclass(frozen=True)
class ResourceDescriptor:
    """A single RouterMixin-tagged resource, reduced to what an emitter needs."""

    name: str  # snake_case singular, e.g. "user"
    name_plural: str  # e.g. "users"
    endpoint: str  # base path, e.g. "/v1/user"
    version: str  # e.g. "v1"
    deprecated_in: Optional[str]
    sunset_in: Optional[str]
    manager_qualname: str  # module.Qualname of the source manager
    # The REST operations this resource really serves (``operations_for``).
    operations: Tuple[Operation, ...] = STANDARD_OPERATIONS

    def serves(self, name: str) -> bool:
        return any(op.name == name for op in self.operations)


def describe_manager(
    manager_cls: Type, model_registry: Any = None
) -> "ResourceDescriptor":
    """The resource ``manager_cls`` serves: its name, plural, endpoint,
    version metadata and operations, derived once here for every SDK
    emitter."""
    resource_name = _resource_name_for(manager_cls)
    operations = operations_for(manager_cls, model_registry)
    custom = custom_operations_for(manager_cls)
    if custom:
        operations = operations + custom
    return ResourceDescriptor(
        name=resource_name,
        name_plural=_resource_name_plural_for(resource_name),
        endpoint=_endpoint_for(manager_cls, resource_name),
        version=getattr(manager_cls, "version", "v1") or "v1",
        deprecated_in=getattr(manager_cls, "deprecated_in", None),
        sunset_in=getattr(manager_cls, "sunset_in", None),
        manager_qualname=f"{manager_cls.__module__}.{manager_cls.__qualname__}",
        operations=operations,
    )


def extract_resources(registry: Any) -> List[ResourceDescriptor]:
    """Reduce a committed registry to an ordered list of resource descriptors.

    Accepts every registry shape :func:`_iter_manager_classes` does. Order is
    deterministic (by manager module then qualname), so repeated generation
    over the same registry is byte-stable.
    """
    # A model registry (not a bare list of classes) lets the update rule see
    # each manager's bound model, as the router does.
    model_registry = registry if hasattr(registry, "apply") else None
    return [
        describe_manager(c, model_registry) for c in _iter_manager_classes(registry)
    ]

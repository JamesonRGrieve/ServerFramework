# SPDX-License-Identifier: AGPL-3.0-or-later
import inspect
import json
import sys
from contextlib import contextmanager
from enum import Enum, IntEnum
from types import ModuleType
from typing import (
    Annotated,
    Any,
    AsyncGenerator,
    Callable,
    Dict,
    FrozenSet,
    Hashable,
    Iterable,
    Iterator,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    Type,
    TypeGuard,
    cast,
    get_args,
    get_origin,
)

import strawberry
from zephyrex.lib import Naming
from graphql import GraphQLError
from pydantic import BaseModel
from strawberry.types import Info

from zephyrex.lib.AbstractPydantic2 import ErrorHandlerMixin
from zephyrex.lib.Environment import inflection, plural_noun
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.lib.Preconditions import PreconditionError, expect_versions
from zephyrex.lib.TypeUnions import unwrap_optional
from zephyrex.pydantic2.fastapi.types import AuthType, RouterMixin, RouteType
from zephyrex.pydantic2.strawberry.announce import announce_table, event_message
from zephyrex.pydantic2.strawberry.bus import SubscriptionBus, subscription_bus
from zephyrex.pydantic2.manager_contract import (
    ManagerContract,
    SelfScopedManagerContract,
)
from zephyrex.pydantic2.util import (
    is_reference_field_name,
    reference_relationship_name,
)

from .scalars import ANY_SCALAR, DICT_SCALAR, TYPE_MAPPING, _type_introspector
from .fields import convert_field_name, _versioned_field
from .contributions import (
    FieldContribution,
    FieldKind,
    GraphQLContributionRegistry,
    _apply_federation_directives,
    _diff_signatures,
    gql_contribution_registry,
)
from .dataloader import RequestDataLoader, build_request_dataloaders

# Sentinel distinguishing "no result supplied" from a legitimately ``None``
# result in ``_publish_mutation_event`` — create/update may broadcast a ``None``
# result (serialized to the string ``"None"``), which a plain ``None`` default
# could not tell apart from delete's id-only payload.
_UNSET: Any = object()

# Key under which the per-request reverse-navigation DataLoader cache is stored
# on the shared GraphQL request context. Every parent object resolving the same
# reverse field within one request reuses one DataLoader, so their loads
# coalesce into a single batched ``manager.list(<fk> IN (...))`` query.
_REVERSE_NAV_LOADER_KEY: str = "_reverse_nav_dataloaders"

# GraphQL error codes for a refused ``ifMatch``, by HTTP status.
_PRECONDITION_CODES: Dict[int, str] = {
    412: "PRECONDITION_FAILED",
    428: "PRECONDITION_REQUIRED",
}


# What one GraphQL document may ask for, unless the deployment's settings
# say otherwise: nesting depth, parsed tokens and aliases.
GQL_MAX_DEPTH = 10
GQL_MAX_TOKENS = 5000
GQL_MAX_ALIASES = 30


def _positive_setting(name: str, default: int) -> int:
    """A positive integer setting, or ``default`` when it is unset or not one."""
    from zephyrex.lib.Environment import env

    try:
        value = int(env(name) or default)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


@contextmanager
def _mutation_precondition(
    manager: Any, entity_id: str, if_match: Optional[str]
) -> Iterator[None]:
    """A mutation's ``ifMatch`` holds its write as a REST If-Match does. A
    refusal is a GraphQL error whose extensions carry the REST body
    (``current`` for a stale one) with its ``code`` and HTTP ``status``."""
    try:
        with expect_versions(manager, {entity_id: if_match}):
            yield
    except PreconditionError as exc:
        extensions = {
            "code": _PRECONDITION_CODES[exc.status_code],
            "status": exc.status_code,
            **exc.body(),
        }
        raise GraphQLError(exc.message, extensions=extensions) from exc


@contextmanager
def _deleted_rows(manager: Any, include_deleted: bool) -> Iterator[None]:
    """``includeDeleted`` on a get or list field, as REST's
    ``include_deleted``: ROOT reads its tombstones inside ``audit_reads()``;
    anyone else asking is refused (FORBIDDEN, 403); false reads live."""
    if not include_deleted:
        yield
        return
    from fastapi import HTTPException

    from zephyrex.database.AbstractDatabaseEntity import audit_reads
    from zephyrex.pydantic2.fastapi.include_deleted import ROOT_ONLY, require_root

    try:
        require_root(manager)
    except HTTPException as exc:
        raise GraphQLError(
            ROOT_ONLY, extensions={"code": "FORBIDDEN", "status": 403}
        ) from exc
    with audit_reads():
        yield


def _is_plain_pydantic_model(candidate: Any) -> TypeGuard[Type[BaseModel]]:
    """A Pydantic model class that is not itself a Strawberry type."""
    return (
        isinstance(candidate, type)
        and issubclass(candidate, BaseModel)
        and not hasattr(candidate, "__strawberry_definition__")
    )


def _input_values(
    model: Type[BaseModel], given: Any, *, nested: bool
) -> Dict[str, Any]:
    """A Strawberry input as ``model``'s fields: each GraphQL name
    (``apiKey``) back to the model's own (``api_key``), a nested input as its
    own model's fields. A field left out (None) is not given when it may be
    left out (it has a default, or it is nested), so its default applies
    and a partial write names only what the client sent."""
    values: Dict[str, Any] = {}
    for name, field in model.model_fields.items():
        value = getattr(given, convert_field_name(name), None)
        if value is None and (nested or not field.is_required()):
            continue
        values[name] = _input_value(field.annotation, value)
    return values


def _input_value(annotation: Any, value: Any) -> Any:
    declared = unwrap_optional(annotation)
    if isinstance(value, list):
        args = get_args(declared) if get_origin(declared) is list else ()
        return [_input_value(args[0] if args else Any, item) for item in value]
    if (
        _is_plain_pydantic_model(declared)
        and value is not None
        and hasattr(value, "__strawberry_definition__")
    ):
        return _input_values(declared, value, nested=True)
    return value


# A list field's page when the query names none, as REST's default.
DEFAULT_PAGE_SIZE = 100

# A filter input field is ``<model field>_<suffix>``; each suffix is one
# comparison.
_FILTER_OPERATORS = {"contains": "contains", "equals": "eq", "gt": "gt", "lt": "lt"}


def _page(limit: Optional[int], offset: Optional[int]) -> Tuple[int, int]:
    """A list field's ``limit`` and ``offset``, held to what REST allows: a
    page of 1 to ``MAX_PAGE_SIZE`` records from a non-negative offset. An
    unnamed limit is ``DEFAULT_PAGE_SIZE``; a value out of range is refused,
    never widened (a negative LIMIT means no limit to SQLite)."""
    from zephyrex.pydantic2.fastapi.limits import MAX_PAGE_SIZE

    if limit is None:
        limit = DEFAULT_PAGE_SIZE
    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise GraphQLError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
    if offset is None:
        offset = 0
    if offset < 0:
        raise GraphQLError("offset must not be negative")
    return limit, offset


def _field_permission_check(manager: Any) -> Optional[Callable[[str], bool]]:
    """The requester's permission check for field ACL, or None when the
    manager has none (framework-internal callers). An import failure is not
    "no ACL": it propagates, so a broken install fails closed."""
    from zephyrex.pydantic2.fastapi import _resolve_has_permission

    return _resolve_has_permission(manager)


def _filter_comparisons(manager: Any, given: Any) -> List[Any]:
    """The comparisons a list field's ``filter`` input names. Filtering on a
    field the requester may not read is refused: the rows that match would
    tell its value."""
    if given is None:
        return []
    from zephyrex.lib.FieldACL import validate_query_field_access
    from zephyrex.logic.AbstractLogicManager.models import FieldComparison

    model_cls = type(manager).Model
    named = []
    for name, value in vars(given).items():
        if value is None or name.startswith("_"):
            continue
        field_name, _, suffix = name.rpartition("_")
        operator = _FILTER_OPERATORS.get(suffix)
        if operator is None or field_name not in model_cls.model_fields:
            raise GraphQLError(f"Unknown filter {convert_field_name(name)}")
        named.append(FieldComparison(model_cls, field_name, operator, value))
    refused = validate_query_field_access(
        model_cls,
        [comparison.field_name for comparison in named],
        _field_permission_check(manager),
        context="filter",
    )
    if refused:
        raise GraphQLError(
            "Cannot filter on " + ", ".join(convert_field_name(f) for f in refused)
        )
    return named


_SORT_ORDERS = ("asc", "desc")


@strawberry.type
class BatchCreateOutcome:
    """One item of a batch create (SFO #17), as REST's batch answers it:
    ``created`` with its id, or ``error`` with the status and message the
    single create would have answered (or ``queued``/``silent_dropped``)."""

    index: int
    outcome: str
    id: Optional[str] = None
    status_code: Optional[int] = None
    message: Optional[str] = None


def _batch_outcome(outcome: Dict[str, Any]) -> BatchCreateOutcome:
    error = outcome.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    return BatchCreateOutcome(
        index=outcome["index"],
        outcome=outcome["outcome"],
        id=outcome.get("id"),
        status_code=outcome.get("status_code") or outcome.get("status"),
        message=None if message is None else str(message),
    )


def _sort(
    manager: Any, sort_by: Optional[str], sort_order: Optional[str]
) -> Dict[str, Any]:
    """The order a list field's ``sortBy`` and ``sortOrder`` name (SFO #39),
    held to the rules REST holds ``sort_by`` to: a field of the model, not
    write-only, and one the requester may read (an order tells a value as a
    filter does); ``asc`` or ``desc``."""
    order = (sort_order or "asc").lower()
    if order not in _SORT_ORDERS:
        raise GraphQLError("sortOrder is asc or desc")
    if sort_by is None:
        if sort_order is not None:
            raise GraphQLError("sortOrder needs sortBy")
        return {}
    from zephyrex.lib.FieldACL import validate_query_field_access
    from zephyrex.lib.WriteOnly import write_only_fields

    model_cls = type(manager).Model
    name = Naming.snakecase(sort_by)
    if name not in model_cls.model_fields or name in write_only_fields(model_cls):
        raise GraphQLError(f"Cannot sort by {sort_by}")
    if validate_query_field_access(
        model_cls, [name], _field_permission_check(manager), context="sort_by"
    ):
        raise GraphQLError(f"Cannot sort by {sort_by}")
    return {"sort_by": name, "sort_order": order}


class SchemaModelSource(Protocol):
    """What schema generation reads from a model registry."""

    @property
    def bound_models(self) -> Iterable[Type[BaseModel]]: ...

    @property
    def model_relationships(self) -> Sequence[Tuple[Any, ...]]: ...

    def apply(self, type: Type[Any], /) -> Type[Any]: ...

    def action_managers(self) -> List[type]: ...


def _credential(params: Dict[str, Any], name: str) -> Optional[str]:
    """A credential from a connection_init payload: the key as given or in
    lower case (clients send both), and a string only."""
    value = params.get(name, params.get(name.lower()))
    return value if isinstance(value, str) and value else None


def _event_channel_base(manager_class: Any) -> str:
    """The broadcast channel prefix for one manager's CRUD events. Publishers
    and subscriptions both use it: they once used three different names (the
    GraphQL type, the model, the manager), so no event reached a subscriber."""
    return str(manager_class.__name__.lower())


def _event_entity_id(message: Any) -> Optional[str]:
    """The id a published CRUD event names, or ``None`` for an unreadable one."""
    try:
        entity_id = json.loads(message)["id"]
    except (TypeError, ValueError, KeyError):
        return None
    return str(entity_id) if entity_id is not None else None


class _ClosedModelRegistry:
    """Stands in for the model registry of a closed GraphQLManager: any use
    is a bug (the app is disposed), so it raises instead of half-working."""

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError(
            f"GraphQLManager is closed (its app was disposed): no {name!r}"
        )


class GraphQLManager(ErrorHandlerMixin):
    """Main GraphQL schema manager that generates schemas from ModelRegistry"""

    def __init__(
        self,
        model_registry: SchemaModelSource,
        contribution_registry: Optional[GraphQLContributionRegistry] = None,
    ) -> None:
        """Initialize SchemaManager with ModelRegistry.

        ``contribution_registry`` defaults to the process-wide singleton from
        :mod:`zephyrex.lib.GraphQLContribution`. Item 46 -- extension-
        contributed Query/Mutation/Subscription roots, custom types,
        federation directives, and DataLoaders are merged into the schema
        on every :meth:`create_schema` call. The manager subscribes to
        registry mutations so a subsequent extension install/uninstall
        rebuilds the schema with a logged diff.
        """
        if not model_registry:
            raise ValueError("ModelRegistry instance is required")

        self.model_registry = model_registry
        self._contributions: GraphQLContributionRegistry = (
            contribution_registry or gql_contribution_registry()
        )
        self._last_schema_signature: Optional[Tuple[Tuple[str, ...], ...]] = None
        self._contributions.subscribe_rebuild(self._on_contributions_changed)

        # Legacy generator references for backward compatibility with tests
        class MockGenerator:
            def _convert_filter_to_search_params(
                self, filter_obj: Optional[Any]
            ) -> Dict[str, Any]:
                return {} if filter_obj is None else {}

            def _extract_nested_data(self, data_dict: Dict[str, Any]) -> Dict[str, Any]:
                if not data_dict:
                    return {}
                # Extract nested fields (fields with dict/list values)
                nested_data: Dict[str, Any] = {}
                keys_to_remove: List[str] = []
                for key, value in data_dict.items():
                    if isinstance(value, (dict, list)):
                        nested_data[key] = value
                        keys_to_remove.append(key)
                # Remove nested fields from original dict
                for key in keys_to_remove:
                    del data_dict[key]
                return nested_data

        self.filter_generator = MockGenerator()
        self.type_generator = MockGenerator()
        self.resolver_generator = MockGenerator()
        self.batch_result_generator = MockGenerator()

        # Schema caches
        self._query_fields: Dict[str, Any] = {}
        self._mutation_fields: Dict[str, Any] = {}
        self._subscription_fields: Dict[str, Any] = {}

        # Type registry to ensure types are created only once
        self._type_registry: Dict[Type[BaseModel], Type] = (
            {}
        )  # model_class -> GraphQL type
        self._input_type_registry: Dict[Tuple[Type[BaseModel], str], Type] = (
            {}
        )  # (model_class, suffix) -> GraphQL input type
        # Models whose nested input type is being built (a model nested in
        # itself is taken as a JSON object rather than recursing forever).
        self._input_types_being_created: Set[Type[BaseModel]] = set()

        # Add relationship tracking
        self._forward_relationships: Dict[
            Type[BaseModel], Dict[str, Type[BaseModel]]
        ] = {}  # model -> {field: target_model}
        self._reverse_relationships: Dict[
            Type[BaseModel], Dict[str, Tuple[Type[BaseModel], str]]
        ] = {}  # model -> {field: (source_model, source_field)}
        self._analyzed_models: Set[Type[BaseModel]] = set()

        # Track types currently being created to prevent infinite recursion
        self._types_being_created: Set[Type[BaseModel]] = set()
        # Final GraphQL names of the types being created, fixed before their
        # fields are built so circular references can name them.
        self._pending_type_names: Dict[Type[BaseModel], str] = {}
        # Every generated type is published here under its GraphQL name;
        # circular references resolve through strawberry.lazy against it at
        # schema-build time, when every type exists.
        self._types_module = ModuleType(f"{__name__}._generated_{id(self)}")
        sys.modules[self._types_module.__name__] = self._types_module

    def create_schema(self) -> strawberry.Schema:
        """Create complete GraphQL schema from ModelRegistry"""
        # Generate all types, queries, mutations, and subscriptions
        self._generate_all_components()

        # Item 46 -- merge extension-contributed roots, custom types, and
        # federation directives. Collisions raise here at build time.
        self._apply_contributions()

        # Create Query, Mutation, and Subscription types
        query_type = self._create_query_type()
        mutation_type = self._create_mutation_type()
        subscription_type = self._create_subscription_type()

        # In production, disable schema introspection so an unauthenticated
        # client can't enumerate every type/field and a depth-bomb attacker
        # can't iterate the catalogue cheaply. Routed through graphql_developer_tools
        # so APP_ENV / ENVIRONMENT cannot diverge (C-2).
        from zephyrex.lib.Environment import graphql_developer_tools

        schema_extensions: List[Any] = []
        # Introspection, like GraphiQL, only in development (GRAPHQL_DEV_TOOLS).
        # A failure to install the guard fails the build: it once left
        # introspection open in production.
        if not graphql_developer_tools():
            from strawberry.extensions import DisableIntrospection

            schema_extensions.append(DisableIntrospection())

        # Always bound what one document may ask for, before any resolver
        # runs: nesting depth, parsed tokens, and aliases (each alias of a
        # list field is its own query, so aliases multiply work; fragments
        # are counted where they are spread).
        from strawberry.extensions import (
            MaxAliasesLimiter,
            MaxTokensLimiter,
            QueryDepthLimiter,
        )

        schema_extensions.append(
            QueryDepthLimiter(max_depth=_positive_setting("GQL_DEPTH", GQL_MAX_DEPTH))
        )
        schema_extensions.append(
            MaxTokensLimiter(
                max_token_count=_positive_setting("GQL_MAX_TOKENS", GQL_MAX_TOKENS)
            )
        )
        schema_extensions.append(
            MaxAliasesLimiter(
                max_alias_count=_positive_setting("GQL_MAX_ALIASES", GQL_MAX_ALIASES)
            )
        )

        schema = strawberry.Schema(
            query=query_type,
            mutation=mutation_type,
            subscription=subscription_type,
            extensions=schema_extensions,
        )

        self._last_schema_signature = self._snapshot_signature()
        return schema

    # -- Item 46 ------------------------------------------------------------

    def _apply_contributions(self) -> None:
        """Merge extension-contributed roots/types/directives into the schema.

        Walks the contribution registry, applies the three-stage collision
        rule, and folds the winners into ``_query_fields`` /
        ``_mutation_fields`` / ``_subscription_fields``. Custom types are
        registered as known type names so collision detection in
        ``_create_gql_type_from_model`` doesn't double-register the same name.
        """
        if not hasattr(self, "_global_type_names"):
            self._global_type_names: Dict[str, str] = {}

        for kind, bucket in (
            (FieldKind.QUERY, self._query_fields),
            (FieldKind.MUTATION, self._mutation_fields),
            (FieldKind.SUBSCRIPTION, self._subscription_fields),
        ):
            winners = self._contributions.resolve_fields(kind)
            for emitted_name, contribution in winners.items():
                if emitted_name in bucket:
                    logger.warning(
                        f"Extension contribution '{emitted_name}' overrides an"
                        f" auto-generated {kind.value} field; the extension"
                        f" version wins."
                    )
                bucket[emitted_name] = self._wrap_contribution(contribution)

        for emitted_name, contribution in self._contributions.resolve_types().items():  # type: ignore[assignment]
            self._global_type_names.setdefault(
                emitted_name,
                f"{contribution.type_class.__module__}.{contribution.type_class.__name__}",  # type: ignore[attr-defined]
            )
            if contribution.federation_directives:  # type: ignore[attr-defined]
                _apply_federation_directives(
                    contribution.type_class, contribution.federation_directives  # type: ignore[attr-defined]
                )

    def _wrap_contribution(self, contribution: FieldContribution) -> Any:
        """Wrap a contribution's resolver as a Strawberry field/subscription.

        Resolvers receive the Strawberry ``Info`` plus any declared ``args``.
        Subscriptions are wrapped with ``strawberry.subscription``; queries
        and mutations with ``strawberry.field``.
        """
        resolver = self._with_strawberry_types(contribution.resolver)
        if contribution.kind == FieldKind.SUBSCRIPTION:
            return strawberry.subscription(
                resolver, description=contribution.description
            )
        return strawberry.field(resolver, description=contribution.description)

    def _with_strawberry_types(
        self, resolver: Callable[..., Any]
    ) -> Callable[..., Any]:
        """Let a contributed resolver declare plain Pydantic models.

        Contributions such as ``@custom_route`` methods type their ``input``
        and return value with Pydantic models, which Strawberry rejects
        ("Unexpected type"), failing the whole schema build. This wraps such
        a resolver with Strawberry types generated from those models: the
        incoming input is validated back into the Pydantic model, and the
        Pydantic result satisfies the generated output type attribute by
        attribute. Resolvers already typed for Strawberry pass through.
        """
        hints = dict(getattr(resolver, "__annotations__", {}))
        declared_input = hints.get("input")
        declared_output = hints.get("return")
        input_model = (
            declared_input if _is_plain_pydantic_model(declared_input) else None
        )
        output_model = (
            declared_output if _is_plain_pydantic_model(declared_output) else None
        )
        if input_model is None and output_model is None:
            return resolver

        parameters = [
            inspect.Parameter(
                "info", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Info
            )
        ]
        annotations: Dict[str, Any] = {"info": Info}
        for name, parameter in inspect.signature(resolver).parameters.items():
            if name == "info" or parameter.kind is inspect.Parameter.VAR_KEYWORD:
                continue
            annotation = hints.get(name, parameter.annotation)
            if name == "input" and input_model is not None:
                annotation = self._create_input_type_from_model(input_model, "Input")
            parameters.append(parameter.replace(annotation=annotation))
            annotations[name] = annotation
        return_type = (
            self._create_gql_type_from_model(output_model)
            if output_model is not None
            else declared_output
        )
        annotations["return"] = return_type

        async def typed_resolver(info: Info, **kwargs: Any) -> Any:
            if input_model is not None and kwargs.get("input") is not None:
                kwargs["input"] = input_model.model_validate(
                    _input_values(input_model, kwargs["input"], nested=False)
                )
            result = resolver(info=info, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result

        typed_resolver.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
            parameters, return_annotation=return_type
        )
        typed_resolver.__annotations__ = annotations
        typed_resolver.__name__ = resolver.__name__
        typed_resolver.__qualname__ = getattr(
            resolver, "__qualname__", resolver.__name__
        )
        return typed_resolver

    def close(self) -> None:
        """Stop listening to the contribution registry. It is process-wide and
        outlives the app: while subscribed, it holds this manager and through
        it the model registry, the app and its database manager (sf-tests-24b:
        every disposed app stayed alive through it). Its generated types
        module leaves ``sys.modules`` too: it holds every type this manager
        built, and their resolvers hold the manager (sf-tests-24d)."""
        self._contributions.unsubscribe_rebuild(self._on_contributions_changed)
        types_module = getattr(self, "_types_module", None)
        if types_module is not None:
            module_name = types_module.__name__
            if sys.modules.get(module_name) is types_module:
                del sys.modules[module_name]
            for attribute in [k for k in vars(types_module) if not k.startswith("__")]:
                delattr(types_module, attribute)
        # typing's caches can keep a generated type, and through its
        # resolvers this manager, past the app (sf-tests-24k): let go of the
        # registry, and so the app, and fail loudly if anything still calls
        # in.
        self.model_registry = cast(SchemaModelSource, _ClosedModelRegistry())
        self._query_fields.clear()
        self._mutation_fields.clear()
        self._subscription_fields.clear()
        self._type_registry.clear()
        self._input_type_registry.clear()
        self._forward_relationships.clear()
        self._reverse_relationships.clear()
        self._pending_type_names.clear()
        self._analyzed_models.clear()
        self._types_being_created.clear()
        self._input_types_being_created.clear()

    def _on_contributions_changed(self) -> None:
        """Subscriber callback for registry mutations.

        Logs the diff. The actual schema rebuild is performed lazily on the
        next :meth:`create_schema` call (so a flurry of extension installs
        only triggers one rebuild). Callers that need an immediate rebuild
        (extension install/uninstall hot path) call :meth:`rebuild`.
        """
        new_sig = self._snapshot_signature()
        if self._last_schema_signature is None:
            return
        added, removed = _diff_signatures(self._last_schema_signature, new_sig)
        if added or removed:
            logger.info(
                f"GraphQL contribution registry changed -- added: {sorted(added)},"
                f" removed: {sorted(removed)}. Schema will rebuild on next access."
            )

    def rebuild(self) -> strawberry.Schema:
        """Rebuild the merged schema and log the structural diff.

        Called by the extension install/uninstall path (Item 20) when the
        operator wants the new contributions visible immediately rather than
        on the next scheduled rebuild.
        """
        previous = self._last_schema_signature
        # Reset the per-call buckets so a rebuild is a clean recomputation
        # rather than an additive overlay.
        self._query_fields.clear()
        self._mutation_fields.clear()
        self._subscription_fields.clear()
        schema = self.create_schema()
        if previous is not None:
            added, removed = _diff_signatures(
                previous, self._last_schema_signature or ()
            )
            if added or removed:
                logger.info(
                    f"GraphQL schema rebuilt -- added: {sorted(added)},"
                    f" removed: {sorted(removed)}."
                )
        return schema

    def _snapshot_signature(self) -> Tuple[Tuple[str, ...], ...]:
        """Return a structural signature for diffing across rebuilds."""
        return (
            tuple(sorted(self._query_fields.keys())),
            tuple(sorted(self._mutation_fields.keys())),
            tuple(sorted(self._subscription_fields.keys())),
            tuple(sorted(getattr(self, "_global_type_names", {}).keys())),
        )

    def build_request_context(
        self, base_context: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Build the per-request GraphQL context with DataLoaders attached.

        FastAPI/Strawberry callers pass the result as ``context_getter`` so
        every resolver finds ``info.context['dataloaders']``.
        """
        ctx: Dict[str, Any] = dict(base_context or {})
        ctx["dataloaders"] = build_request_dataloaders(self._contributions)
        return ctx

    def _generate_all_components(self) -> None:
        """Generate all GraphQL components from models"""
        # Table-less models (an upstream's records) are served by their
        # managers' typed routes, which reach the upstream live.
        for manager_class in getattr(self.model_registry, "external_managers", list)():
            self._register_custom_routes_for_manager(manager_class)

        # Use model_relationships from the registry
        if (
            not hasattr(self.model_registry, "model_relationships")
            or not self.model_registry.model_relationships
        ):
            logger.warning("No model relationships found in registry")
            return

        successful_models: List[str] = []
        failed_models: List[Tuple[str, str, str]] = []

        # Every model's references are registered before any type is built:
        # a parent's reverse-navigation fields come from its children, and a
        # parent type built before a child is analyzed would lack them.
        for relationship in self.model_registry.model_relationships:
            if relationship and relationship[0] is not None:
                self._analyze_model_relationships(self._applied_model(relationship[0]))

        for relationship in self.model_registry.model_relationships:
            if len(relationship) == 3:
                model_class, ref_model_class, manager_class = relationship
            elif len(relationship) >= 4:
                model_class, ref_model_class, _network_model_class, manager_class = (
                    relationship[:4]
                )
            else:
                continue
            model_name = model_class.__name__ if model_class else "Unknown"
            try:
                self._generate_components_for_model(model_class, manager_class)
                self._register_custom_routes_for_manager(manager_class)
                successful_models.append(model_name)
            except Exception as e:
                module_name = model_class.__module__ if model_class else "unknown"
                failed_models.append((model_name, module_name, str(e)))
                logger.error(
                    f"Failed to generate GraphQL components for {model_name} "
                    f"(module: {module_name}): {str(e)}. "
                    f"Continuing with other models..."
                )

        # Managers with no model serve custom routes only; they are not in
        # the model relationships above.
        for manager_class in self.model_registry.action_managers():
            self._register_custom_routes_for_manager(manager_class)

        # Log summary
        logger.info(
            f"GraphQL generation complete. "
            f"Successful: {len(successful_models)} models, "
            f"Failed: {len(failed_models)} models"
        )

        if failed_models:
            logger.error("Failed models:")
            for model_name, module_name, error in failed_models:
                logger.error(f"  - {model_name} ({module_name}): {error}")

    def _register_custom_routes_for_manager(self, manager_class: Any) -> None:
        """Item 40 GraphQL half: project ``@custom_route`` methods into the
        contribution registry so they appear in the merged Query/Mutation.

        A mis-declared route fails the build, as it does on the REST side,
        rather than silently disappearing from the schema.
        """
        from zephyrex.lib.CustomRoute import register_custom_routes_to_graphql

        def manager_for(info: Info, auth_type: AuthType) -> Any:
            # Resolvers are built once per (manager, method) and shared by
            # every app in the process, so the registry is the serving app's,
            # read from the request, never one captured here. The requester
            # is decided as on REST: a public route runs without one; any
            # other needs the caller's.
            registry = info.context["request"].app.state.model_registry
            requester_id = None
            if auth_type != AuthType.NONE:
                requester_id = self._get_context_from_info(info).get("requester_id")
                if not requester_id:
                    raise PermissionError(
                        "Unable to authenticate user for GraphQL query - no "
                        "requester_id found in context"
                    )
            return manager_class(model_registry=registry, requester_id=requester_id)

        register_custom_routes_to_graphql(
            manager_class, manager_for, contribution_registry=self._contributions
        )

    def _generate_components_for_model(
        self, model_class: Type[BaseModel], manager_class: Type[ManagerContract]
    ) -> None:
        """Generate all components for a specific model class"""
        if not model_class or not manager_class:
            return

        # Skip extension models - they enhance existing types, don't create new ones
        if (
            hasattr(model_class, "_is_extension_model")
            and model_class._is_extension_model
        ):
            target = getattr(model_class, "_extension_target", None)
            logger.debug(
                f"Skipping GraphQL generation for extension model {model_class.__name__} "
                f"(extends {getattr(target, '__name__', 'Unknown')})"
            )
            return

        model_name = model_class.__name__
        logger.debug(f"Generating GraphQL components for {model_name}")

        # Strip "Model" suffix for GraphQL field names and convert to camelCase
        base_name = model_name.removesuffix("Model")
        model_name_camel = convert_field_name(base_name)
        model_name_plural = plural_noun(model_name_camel)

        try:
            # Apply model registry to get extension-enhanced version
            base_model: Optional[Type[BaseModel]] = getattr(
                manager_class, "Model", None
            )
            if base_model is None:
                logger.error(f"Manager {manager_class.__name__} has no Model")
                return

            try:
                registry_model = self.model_registry.apply(base_model)
            except Exception as e:
                logger.warning(
                    f"Model {base_model.__name__} not found in registry during GraphQL generation "
                    f"({e.__class__.__name__}: {e})"
                )
                logger.debug(
                    f"Available models in registry: {[m.__name__ for m in self.model_registry.bound_models]}"
                )

                # Fallback to the original model to ensure GraphQL fields are generated
                registry_model = base_model

            # Generate GraphQL types using standardized error handling
            type_operations: Dict[str, Callable[[], Type]] = {
                "graphql_type": lambda: self._create_gql_type_from_model(
                    registry_model
                ),
                "create_input": lambda: self._create_input_type_from_model(
                    registry_model, "Create"
                ),
                "update_input": lambda: self._create_input_type_from_model(
                    registry_model, "Update"
                ),
                "filter_input": lambda: self._create_filter_type_from_model(
                    registry_model
                ),
            }

            type_results: Dict[str, Type] = self.batch_safe_operation(
                type_operations, strict=True
            )
            gql_type: Type = type_results["graphql_type"]
            create_input: Type = type_results["create_input"]
            update_input: Type = type_results["update_input"]
            filter_input: Type = type_results["filter_input"]

            # GraphQL serves exactly the CRUD operations REST serves for this
            # manager: an operation a manager keeps off REST (an MFA method's
            # plain delete, an API key's update) must not open here instead.
            operations = self._crud_operations(manager_class)
            readable = bool(operations & {RouteType.GET, RouteType.LIST})
            if RouteType.GET in operations:
                self._add_query_resolver(model_name_camel, gql_type, manager_class)
            if operations & {RouteType.LIST, RouteType.SEARCH}:
                self._add_list_query_resolver(
                    model_name_plural, gql_type, manager_class, filter_input
                )
            if RouteType.CREATE in operations:
                self._add_create_mutation_resolver(
                    f"create{base_name}", gql_type, manager_class, create_input
                )
                if not self._is_self_scoped(manager_class):
                    self._add_batch_create_mutation_resolver(
                        f"create{base_name}Batch", manager_class, create_input
                    )
            if RouteType.UPDATE in operations:
                self._add_update_mutation_resolver(
                    f"update{base_name}", gql_type, manager_class, update_input
                )
            if RouteType.DELETE in operations:
                self._add_delete_mutation_resolver(f"delete{base_name}", manager_class)
            if readable:
                for event in ("Created", "Updated", "Deleted"):
                    self._add_subscription_resolver(
                        f"{model_name_camel}{event}", manager_class, event.lower()
                    )
                self._announce_writes(manager_class)

            logger.log("SQL", f"Generated GraphQL components for {model_name}")

        except Exception as e:
            # Include module information for better debugging
            module_info = f" (module: {model_class.__module__})" if model_class else ""
            logger.error(
                f"Failed to generate components for {model_name}{module_info}: {e}"
            )
            # Re-raise to be caught by the outer try-catch for proper error isolation
            raise

    def _applied_model(self, model_class: Type[BaseModel]) -> Type[BaseModel]:
        """The registry-applied model (with extension fields) when the
        registry applies one, else ``model_class``."""
        apply_fn = getattr(self.model_registry, "apply", None)
        if not callable(apply_fn):
            return model_class
        try:
            applied_model = apply_fn(model_class)
        except Exception as e:
            logger.debug(f"Registry could not apply {model_class.__name__}: {e}")
            return model_class
        if isinstance(applied_model, type) and hasattr(applied_model, "model_fields"):
            return applied_model
        return model_class

    def _create_gql_type_from_model(self, model_class: Type[BaseModel]) -> Any:
        """Create a GraphQL type from a Pydantic model.

        Returns the strawberry type, or for a circular reference to a type
        still being built, a lazy annotation that names it."""
        model_class = self._applied_model(model_class)

        # Check if type already exists in registry
        if model_class in self._type_registry:
            return self._type_registry[model_class]

        # Check if we're already creating this type (prevent infinite recursion)
        if model_class in self._types_being_created:
            # A circular reference: name the type lazily; it is published in
            # ``_types_module`` once built.
            return Annotated[
                self._pending_type_names[model_class],
                strawberry.lazy(self._types_module.__name__),
            ]

        # Mark this type as being created
        self._types_being_created.add(model_class)

        try:
            # Analyze relationships first
            self._analyze_model_relationships(model_class)

            # Debug log relationships for this model
            if model_class in self._reverse_relationships:
                logger.debug(
                    f"Reverse relationships for {model_class.__name__}: {list(self._reverse_relationships[model_class].keys())}"
                )

            base_name = model_class.__name__.removesuffix("Model")

            module_name = model_class.__module__ or __name__

            if module_name not in sys.modules:
                placeholder_module = ModuleType(module_name)
                sys.modules[module_name] = placeholder_module

            # Check if this is from an extension and add prefix to avoid collisions
            module_parts = module_name.split(".")
            if len(module_parts) > 1 and module_parts[0] == "extensions":
                # For extension models, prefix with the extension name
                extension_name = module_parts[1]
                type_name = f"{extension_name.title()}{base_name}Type"
            else:
                type_name = f"{base_name}Type"

            # Check if a type with this name already exists
            # This is a global registry to track all type names
            if not hasattr(self, "_global_type_names"):
                self._global_type_names: Dict[str, str] = {}  # type: ignore[no-redef]

            if type_name in self._global_type_names:
                existing_model = self._global_type_names[type_name]
                current_model = f"{model_class.__module__}.{model_class.__name__}"

                if existing_model == current_model:
                    logger.debug(
                        f"Type '{type_name}' already created for model {existing_model}, returning existing type"
                    )
                    existing_type = self._type_registry.get(model_class)
                    if existing_type is None:
                        for registered_model, gql_type in self._type_registry.items():
                            if (
                                registered_model.__module__ == model_class.__module__
                                and registered_model.__name__ == model_class.__name__
                            ):
                                existing_type = gql_type
                                self._type_registry[model_class] = gql_type
                                break
                    if existing_type is not None:
                        return existing_type
                    logger.warning(
                        "Stale GraphQL type registry entry detected for %s; regenerating",
                        current_model,
                    )
                    del self._global_type_names[type_name]
                else:
                    # Different models with same name - need to make it unique
                    logger.warning(
                        f"Type name collision: '{type_name}' already exists for {existing_model}. "
                        f"Current model: {current_model}"
                    )

                    # Generate a unique name by including module information
                    module_parts = model_class.__module__.split(".")
                    if len(module_parts) > 1:
                        if module_parts[0] == "extensions":
                            # For extensions, use extension name as prefix
                            unique_prefix = module_parts[1].title()
                        elif module_parts[0] == "logic":
                            # For logic models, use "Core" as prefix
                            unique_prefix = "Core"
                        else:
                            # For other modules, use the first part
                            unique_prefix = module_parts[0].title()

                        original_type_name = type_name
                        type_name = f"{unique_prefix}{type_name}"

                        # Check if the prefixed name also collides
                        counter: int = 1
                        while type_name in self._global_type_names:
                            existing = self._global_type_names[type_name]
                            if existing == current_model:
                                # Found our own type with this name, return it
                                logger.debug(
                                    f"Found existing type '{type_name}' for model {current_model}"
                                )
                                return self._type_registry[model_class]
                            # Still colliding, add a counter
                            type_name = f"{unique_prefix}{original_type_name}{counter}"
                            counter += 1

                        logger.info(f"Using unique type name: {type_name}")

            # Register the type name
            self._global_type_names[type_name] = (
                f"{model_class.__module__}.{model_class.__name__}"
            )
            self._pending_type_names[model_class] = type_name

            annotations, field_name_mappings = self._build_field_annotations(
                model_class
            )
            fields_dict = self._build_type_fields_dict(
                model_class, annotations, field_name_mappings
            )

            # Create the type class with proper annotations and methods
            type_class = type(type_name, (), fields_dict)

            # Add module information to avoid name collisions
            # Store the module path in the type for debugging
            type_class.__module__ = module_name

            gql_type = strawberry.type(type_class)

            # Register the type
            self._type_registry[model_class] = gql_type
            setattr(self._types_module, type_name, gql_type)

            logger.debug(
                f"Created GraphQL type '{type_name}' for model {model_class.__module__}.{model_class.__name__}"
            )

            return gql_type
        finally:
            # Remove from types being created
            self._types_being_created.discard(model_class)
            self._pending_type_names.pop(model_class, None)

    def _build_field_annotations(
        self, model_class: Type[BaseModel]
    ) -> Tuple[Dict[str, Type], Dict[str, str]]:
        """Build the GraphQL field annotations + a camelCase->snake_case name map.

        Converts each model field to its GraphQL type (camelCasing the name) and
        appends reverse-navigation list fields. Extracted from
        _create_gql_type_from_model so that method reads as named phases.
        """
        # Create field annotations for the class
        annotations: Dict[str, Type] = {}
        # Track field name mappings for resolvers (camelCase -> snake_case)
        field_name_mappings: Dict[str, str] = {}

        for field_name, field_info in model_class.model_fields.items():
            # Write-only fields (``Field(exclude=True)``) are never readable.
            if field_info.exclude:
                continue
            field_type = field_info.annotation

            # Debug logging for ActivityState field
            if "state" in field_name and "Activity" in model_class.__name__:
                logger.debug(
                    f"Processing field {field_name} in {model_class.__name__}: "
                    f"field_type={field_type}, type={type(field_type)}, "
                    f"is_dict={isinstance(field_type, dict)}"
                )

            gql_field_type = self._convert_python_type_to_gql(field_type)
            # Convert snake_case field names to camelCase for GraphQL (GraphQL convention)
            gql_field_name = convert_field_name(field_name)
            annotations[gql_field_name] = gql_field_type
            # Store mapping for resolver if names differ
            if gql_field_name != field_name:
                field_name_mappings[gql_field_name] = field_name

        # Add reverse navigation properties
        if model_class in self._reverse_relationships:
            for reverse_field_name, (
                source_model,
                source_field,
            ) in self._reverse_relationships[model_class].items():
                # Add annotation for the reverse field using the lazy type
                source_gql_type: Type = self._get_or_create_type(source_model)
                annotations[reverse_field_name] = List[source_gql_type]  # type: ignore[valid-type]

        # Always add at least one field to avoid empty type error
        if not annotations:
            annotations["_dummy"] = Optional[str]  # type: ignore[assignment]

        return annotations, field_name_mappings

    def _build_type_fields_dict(
        self,
        model_class: Type[BaseModel],
        annotations: Dict[str, Type],
        field_name_mappings: Dict[str, str],
    ) -> Dict[str, Any]:
        """Assemble the strawberry fields dict: annotations + name-mapping and
        reverse-navigation field resolvers. Extracted from
        _create_gql_type_from_model."""
        # Create fields dict to hold strawberry fields with resolvers
        fields_dict: Dict[str, Any] = {"__annotations__": annotations}

        # Add field resolvers for camelCase -> snake_case mapping
        # Strawberry needs explicit resolvers when GraphQL field names differ from Python attribute names
        for gql_field_name, pydantic_field_name in field_name_mappings.items():
            # Create a resolver that maps the camelCase GraphQL field to the snake_case Pydantic attribute
            def make_resolver(py_field_name: str):
                def resolver(root) -> Any:
                    # root is the Pydantic model instance
                    return getattr(root, py_field_name, None)

                return resolver

            # Use strawberry.field with a resolver to map GraphQL field name to Python attribute
            fields_dict[gql_field_name] = strawberry.field(
                resolver=make_resolver(pydantic_field_name)
            )

        # A field with a pydantic field serializer answers what the model
        # serializes, as REST does: reading the attribute would bypass it
        # (a secret setting's serializer withholds its value).
        serialized_fields = {
            field
            for decorator in model_class.__pydantic_decorators__.field_serializers.values()
            for field in decorator.info.fields
        }
        graphql_name = {py: gql for gql, py in field_name_mappings.items()}
        for py_field in sorted(serialized_fields):
            if py_field not in annotations and py_field not in graphql_name:
                continue

            def make_serialized_resolver(name: str):
                def resolver(root) -> Any:
                    if hasattr(root, "model_dump"):
                        return root.model_dump(include={name}).get(name)
                    return getattr(root, name, None)

                return resolver

            fields_dict[graphql_name.get(py_field, py_field)] = strawberry.field(
                resolver=make_serialized_resolver(py_field)
            )

        # Add navigation resolver methods for reverse relationships
        if model_class in self._reverse_relationships:
            for reverse_field_name, (
                source_model,
                source_field,
            ) in self._reverse_relationships[model_class].items():
                # Create a resolver method for this reverse relationship
                resolver = self._create_reverse_navigation_resolver(
                    model_class, source_model, source_field, reverse_field_name
                )
                # Add the resolver as a method on the type using strawberry.field
                # This creates a proper GraphQL field with the resolver
                fields_dict[reverse_field_name] = strawberry.field(
                    resolver=resolver,
                    description=f"List of related {source_model.__name__} objects",
                )

        # References load the row they point at; the DTO carries only the id.
        for nav_field, target_model in self._forward_relationships.get(
            model_class, {}
        ).items():
            gql_name = convert_field_name(nav_field)
            if gql_name not in annotations:
                continue
            fields_dict[gql_name] = strawberry.field(
                resolver=self._create_forward_navigation_resolver(
                    target_model, nav_field, annotations[gql_name]
                ),
                description=f"The related {target_model.__name__}",
            )

        return fields_dict

    def _create_input_type_from_model(
        self, model_class: Type[BaseModel], suffix: str
    ) -> Type:
        """Create a GraphQL input type from a Pydantic model"""
        # Check if input type already exists in registry
        registry_key = (model_class, suffix)
        if registry_key in self._input_type_registry:
            return self._input_type_registry[registry_key]

        base_name = model_class.__name__.removesuffix("Model")

        # Check if this is from an extension and add prefix to avoid collisions
        module_parts = model_class.__module__.split(".")
        if len(module_parts) > 1 and module_parts[0] == "extensions":
            # For extension models, prefix with the extension name
            extension_name = module_parts[1]
            input_name = f"{extension_name.title()}{base_name}{suffix}Input"
        else:
            input_name = f"{base_name}{suffix}Input"

        # Check if model has nested Create/Update classes
        if suffix == "Create" and hasattr(model_class, "Create"):
            base_model = model_class.Create
        elif suffix == "Update" and hasattr(model_class, "Update"):
            base_model = model_class.Update
        else:
            base_model = model_class

        # Extract fields from model_fields (includes inherited fields from mixins)
        annotations: Dict[str, Type] = {}
        for field_name, field_info in base_model.model_fields.items():
            field_type = field_info.annotation

            # Debug logging for ActivityState field
            if "state" in field_name and "Activity" in base_model.__name__:
                logger.debug(
                    f"Processing input field {field_name} in {base_model.__name__}: "
                    f"field_type={field_type}, type={type(field_type)}, "
                    f"is_dict={isinstance(field_type, dict)}"
                )

            # Make ALL fields optional for GraphQL input types to avoid validation errors
            # This is a common pattern in GraphQL where mutations are more permissive
            if not self._is_already_optional(field_type):
                field_type = Optional[field_type]

            # Convert snake_case field names to camelCase for GraphQL input types
            gql_field_name = convert_field_name(field_name)

            gql_field_type = self._convert_python_type_to_gql_input(field_type)
            annotations[gql_field_name] = gql_field_type

        # Always add at least one field to avoid empty input type error
        if not annotations:
            annotations["_dummy"] = Optional[str]  # type: ignore[assignment]

        # Create the input type class with proper annotations
        # Use strawberry.field with default=None to make all fields truly optional
        input_fields = {}
        for field_name, field_type in annotations.items():
            input_fields[field_name] = strawberry.field(
                default=None, description=f"Optional {field_name}"
            )

        # Create input class dynamically with all fields defaulting to None
        input_class = type(input_name, (), input_fields)
        input_class.__annotations__ = annotations

        input_type = strawberry.input(input_class)

        # Store in registry for future use
        self._input_type_registry[registry_key] = input_type

        return input_type

    def _create_filter_type_from_model(self, model_class: Type[BaseModel]) -> Type:
        """Create a filter input type for a model"""
        base_name = model_class.__name__.removesuffix("Model")

        # Check if this is from an extension and add prefix to avoid collisions
        module_parts = model_class.__module__.split(".")
        if len(module_parts) > 1 and module_parts[0] == "extensions":
            # For extension models, prefix with the extension name
            extension_name = module_parts[1]
            filter_name = f"{extension_name.title()}{base_name}FilterInput"
        else:
            filter_name = f"{base_name}FilterInput"

        # Create basic filter fields for string/numeric fields
        annotations: Dict[str, Type] = {}
        for field_name, field_info in model_class.model_fields.items():
            if field_info.exclude:
                continue
            field_type = field_info.annotation
            if field_type == str:
                annotations[f"{field_name}_contains"] = Optional[str]  # type: ignore[assignment]
                annotations[f"{field_name}_equals"] = Optional[str]  # type: ignore[assignment]
            elif field_type in [int, float]:
                annotations[f"{field_name}_equals"] = Optional[field_type]  # type: ignore[assignment]
                annotations[f"{field_name}_gt"] = Optional[field_type]  # type: ignore[assignment]
                annotations[f"{field_name}_lt"] = Optional[field_type]  # type: ignore[assignment]

        # Always add at least one field to avoid empty input type error
        if not annotations:
            annotations["_dummy"] = Optional[str]  # type: ignore[assignment]

        filter_class = type(filter_name, (), {"__annotations__": annotations})
        return strawberry.input(filter_class)

    def _convert_python_type_to_gql_input(self, python_type: Any) -> Any:
        """The GraphQL annotation of an input field: as
        :meth:`_convert_python_type_to_gql`, except that a nested Pydantic
        model is an input type of its own (an object type is never an
        input). A model nested in itself is taken as a JSON object."""
        inner_type = unwrap_optional(python_type)
        if inner_type is not python_type:
            return Optional[self._convert_python_type_to_gql_input(inner_type)]
        if get_origin(python_type) is list and get_args(python_type):
            item = self._convert_python_type_to_gql_input(get_args(python_type)[0])
            return List[item]  # type: ignore[valid-type]
        if (
            isinstance(python_type, type)
            and issubclass(python_type, BaseModel)
            and not getattr(python_type, "_is_extension_model", False)
        ):
            if python_type in self._input_types_being_created:
                return DICT_SCALAR
            self._input_types_being_created.add(python_type)
            try:
                return self._create_input_type_from_model(python_type, "")
            finally:
                self._input_types_being_created.discard(python_type)
        return self._convert_python_type_to_gql(python_type)

    # ``Any``: annotations such as ``Optional[str]`` are not ``type`` instances.
    def _is_already_optional(self, python_type: Any) -> bool:
        """Check if a type is already Optional (Union with None)"""
        return _type_introspector.is_optional_type(python_type)

    def _convert_python_type_to_gql(self, python_type: Any) -> Any:
        """The GraphQL annotation for a Python type: a strawberry type, a
        scalar, or a typing form (``Optional``/``List``/lazy) around one."""
        try:
            # Handle Optional types
            inner_type = unwrap_optional(python_type)
            if inner_type is not python_type:
                return Optional[self._convert_python_type_to_gql(inner_type)]

            # Handle List types
            if get_origin(python_type) is list:
                args = get_args(python_type)
                return (
                    List[self._convert_python_type_to_gql(args[0])]  # type: ignore[misc]
                    if args
                    else List[str]
                )

            # Handle Dict types
            if get_origin(python_type) is dict:
                return DICT_SCALAR

            # Use type mapping for basic types
            if python_type in TYPE_MAPPING:
                return TYPE_MAPPING[python_type]

            # Handle non-type objects
            if not isinstance(python_type, type):
                return TYPE_MAPPING[str]

            # Handle Enum types
            if issubclass(python_type, Enum):
                try:
                    # Check if it's an IntEnum
                    if issubclass(python_type, IntEnum):
                        return TYPE_MAPPING[int]

                    # Handle string-based enums
                    if str in python_type.__bases__:
                        enum_values: Dict[str, str] = {
                            member.name: member.name
                            for member in python_type.__members__.values()
                        }
                        enum_name = python_type.__name__

                        # Add prefix for extension enums
                        if hasattr(python_type, "__module__") and isinstance(
                            python_type.__module__, str
                        ):
                            module_parts = python_type.__module__.split(".")
                            if (
                                len(module_parts) > 1
                                and module_parts[0] == "extensions"
                            ):
                                enum_name = f"{module_parts[1].title()}{enum_name}"

                        # Build the enum via the functional API: passing a plain
                        # dict to ``type(name, (Enum,), ...)`` raises in CPython
                        # 3.11+ (the namespace must be an ``_EnumDict``), which
                        # silently sent every string-based enum to the String
                        # fallback below instead of emitting a real GraphQL enum.
                        new_enum = Enum(enum_name, enum_values)  # type: ignore[misc]
                        new_enum.__module__ = python_type.__module__
                        return strawberry.enum(new_enum)

                    # Try direct strawberry conversion
                    return strawberry.enum(python_type)
                except Exception:
                    return TYPE_MAPPING[str]

            # Handle constants classes and ProviderType classes
            if (
                hasattr(python_type, "values")
                and callable(getattr(python_type, "values"))
            ) or python_type.__name__.endswith("ProviderType"):
                return TYPE_MAPPING[str]

            # Handle Pydantic models (nested types)
            if issubclass(python_type, BaseModel):
                # Skip extension models
                if (
                    hasattr(python_type, "_is_extension_model")
                    and python_type._is_extension_model
                ):
                    return ANY_SCALAR

                # For nested Pydantic models, create a GraphQL type
                try:
                    return self._get_or_create_type(python_type)
                except Exception:
                    # Return fallback instead of strawberry.lazy
                    return self._type_registry.get(python_type, ANY_SCALAR)

            # Handle extension Type classes
            if (
                hasattr(python_type, "__module__")
                and isinstance(python_type.__module__, str)
                and (
                    python_type.__module__.startswith("zephyrex.extensions.")
                    or python_type.__module__.startswith("extensions.")
                )
                and python_type.__name__.endswith("Type")
            ):
                return TYPE_MAPPING[str]

            # Default fallback
            return ANY_SCALAR

        except Exception as e:
            type_name = getattr(python_type, "__name__", str(python_type))
            module_name = getattr(python_type, "__module__", "unknown")
            logger.warning(
                f"Error converting type {module_name}.{type_name}: {str(e)}. Using ANY_SCALAR."
            )
            return ANY_SCALAR

    def _apply_field_acl(self, manager: Any, result: Any) -> Any:
        """Item 45 — apply field-level ACL to a GraphQL resolver result.

        A restricted field the requester may not read is answered as null
        (or the mask placeholder, under ``FIELD_ACL_SENTINEL=mask``). Rows
        stay model instances: Strawberry and the navigation resolvers read
        them by attribute (``row.id``, ``row.<ref>_id``), and the dict
        ``apply_field_acl_to_response`` returns for REST resolved every
        field to an AttributeError, so a filtered row came back all null.
        A non-null restricted field then errors for a denied requester
        rather than leak. A row that is not a model (a dict) is filtered
        as REST filters it.

        The model class for the ACL lookup is the manager class's
        ``Model``. Returns ``result`` unchanged when the manager has no
        permission check (framework-internal callers). A FieldACL import
        failure propagates: it once returned the result unfiltered.
        """
        if result is None:
            return result
        from zephyrex.lib.FieldACL import (
            MASK_PLACEHOLDER,
            SENTINEL_MASK,
            apply_field_acl_to_response,
            collect_restricted_fields,
        )

        has_perm = _field_permission_check(manager)
        if has_perm is None:
            return result

        model_cls: Optional[Type[BaseModel]] = getattr(type(manager), "Model", None)
        if model_cls is None:
            return result

        denied = [
            name
            for name, required in collect_restricted_fields(model_cls)
            if not all(has_perm(permission) for permission in required)
        ]
        if not denied:
            return result

        import os

        sentinel_mode = os.getenv("FIELD_ACL_SENTINEL")
        hidden = MASK_PLACEHOLDER if sentinel_mode == SENTINEL_MASK else None
        kwargs: Dict[str, Any] = {}
        if sentinel_mode:
            kwargs["sentinel_mode"] = sentinel_mode

        def hide(row: Any) -> Any:
            if isinstance(row, BaseModel):
                return row.model_copy(
                    update={
                        name: hidden
                        for name in denied
                        if name in type(row).model_fields
                    }
                )
            return apply_field_acl_to_response(row, model_cls, has_perm, **kwargs)

        if isinstance(result, list):
            return [hide(row) for row in result]
        return hide(result)

    def _add_query_resolver(
        self,
        field_name: str,
        return_type: Type,
        manager_class: Type[ManagerContract],
    ) -> None:
        """Add a query resolver for getting a single item"""
        # Special handling for user queries - users can only query themselves
        if self._is_self_scoped(manager_class):

            async def user_resolver(info: Info, **kwargs: Optional[str]) -> return_type:  # type: ignore[valid-type]
                try:
                    context = self._get_context_from_info(info)
                    requester_id = context.get("requester_id")
                    if not requester_id:
                        raise Exception(
                            "Unable to authenticate user for GraphQL query - no requester_id found in context"
                        )
                    manager = manager_class(
                        model_registry=self.model_registry, requester_id=requester_id
                    )

                    # For users, always query the requester (no ID parameter allowed)
                    result = manager.get(id=requester_id, include=None, fields=None)
                    return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    raise

            self._query_fields[field_name] = _versioned_field(
                user_resolver, manager_class
            )
        else:
            # Create resolver with only ID parameter to avoid unknown argument errors
            async def resolver(
                id: str, info: Info, include_deleted: bool = False
            ) -> return_type:  # type: ignore[valid-type]
                try:
                    context = self._get_context_from_info(info)
                    requester_id = context.get("requester_id")
                    if not requester_id:
                        raise Exception(
                            "Unable to authenticate user for GraphQL query - no requester_id found in context"
                        )
                    manager = manager_class(
                        model_registry=self.model_registry, requester_id=requester_id
                    )

                    # Call manager.get with just the ID
                    with _deleted_rows(manager, include_deleted):
                        result = manager.get(id=id, include=None, fields=None)
                    return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    raise

            self._query_fields[field_name] = _versioned_field(resolver, manager_class)

    def _add_list_query_resolver(
        self,
        field_name: str,
        return_type: Type,
        manager_class: Type[ManagerContract],
        filter_type: Type,
    ) -> None:
        """Add a query resolver for listing items with filtering and pagination"""
        # Special handling for user list queries
        if self._is_self_scoped(manager_class):

            async def user_list_resolver(
                teamId: Optional[str] = None,
                limit: Optional[int] = DEFAULT_PAGE_SIZE,
                offset: Optional[int] = 0,
                info: Info = None,  # type: ignore[assignment]
                sortBy: Optional[str] = None,
                sortOrder: Optional[str] = None,
                **kwargs: Optional[str],
            ) -> List[return_type]:  # type: ignore[valid-type]
                try:
                    context = self._get_context_from_info(info)
                    requester_id = context.get("requester_id")
                    if not requester_id:
                        raise Exception(
                            "Unable to authenticate user for GraphQL query - no requester_id found in context"
                        )
                    manager = manager_class(
                        model_registry=self.model_registry, requester_id=requester_id
                    )

                    # If teamId is provided, return users in that team
                    if teamId:
                        # Convert camelCase teamId to snake_case team_id
                        filter_params = {"team_id": teamId}
                        for key, value in kwargs.items():
                            snake_key = Naming.snakecase(key)
                            filter_params[snake_key] = value  # type: ignore[assignment]

                        page_limit, page_offset = _page(limit, offset)
                        result = manager.list(
                            offset=page_offset,
                            limit=page_limit,
                            include=None,
                            fields=None,
                            **_sort(manager, sortBy, sortOrder),
                            **filter_params,
                        )
                        return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
                    else:
                        # No teamId provided - return only the requester
                        user = manager.get(id=requester_id, include=None, fields=None)
                        if user is None:
                            return []
                        return [self._apply_field_acl(manager, user)]
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    raise

            self._query_fields[field_name] = _versioned_field(
                user_list_resolver, manager_class
            )
        else:

            async def resolver(
                filter: Optional[filter_type] = None,  # type: ignore[valid-type]
                limit: Optional[int] = DEFAULT_PAGE_SIZE,
                offset: Optional[int] = 0,
                info: Info = None,  # type: ignore[assignment]
                include_deleted: bool = False,
                sort_by: Optional[str] = None,
                sort_order: Optional[str] = None,
            ) -> List[return_type]:  # type: ignore[valid-type]
                try:
                    context = self._get_context_from_info(info)
                    requester_id = context.get("requester_id")
                    if not requester_id:
                        raise Exception(
                            "Unable to authenticate user for GraphQL query - no requester_id found in context"
                        )
                    manager = manager_class(
                        model_registry=self.model_registry, requester_id=requester_id
                    )

                    page_limit, page_offset = _page(limit, offset)
                    order = _sort(manager, sort_by, sort_order)
                    with _deleted_rows(manager, include_deleted):
                        result = manager.list(
                            filters=_filter_comparisons(manager, filter),
                            offset=page_offset,
                            limit=page_limit,
                            include=None,
                            fields=None,
                            **order,
                        )
                    return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    raise

            self._query_fields[field_name] = _versioned_field(resolver, manager_class)

    def _crud_operations(
        self, manager_class: Type[ManagerContract]
    ) -> FrozenSet[RouteType]:
        """The CRUD operations REST serves for ``manager_class`` (see
        ``create_router_from_manager``): none for a manager without
        RouterMixin, its ``routes_to_register`` otherwise (when unset: all,
        less updates where ``serves_updates`` says the model has none).
        The self-scoped user manager keeps its own current-user resolvers."""
        if self._is_self_scoped(manager_class):
            return frozenset(RouteType)
        if not issubclass(manager_class, RouterMixin):
            return frozenset()
        declared = manager_class.routes_to_register
        if declared is None:
            from zephyrex.pydantic2.fastapi.router import serves_updates

            if serves_updates(manager_class, self.model_registry):
                return frozenset(RouteType)
            return frozenset(RouteType) - {RouteType.UPDATE, RouteType.BATCH_UPDATE}
        return frozenset(RouteType(route) for route in declared)

    @staticmethod
    def _is_self_scoped(
        manager_class: Type[ManagerContract],
    ) -> TypeGuard[Type[SelfScopedManagerContract]]:
        """Whether a manager uses the self-scoped User mutation flow.

        The User manager routes create through ``manager_class.register`` and
        drops the ``id`` argument on update/delete (a user acts only on
        itself). Registration is what identifies it: managers whose names
        merely contain "User" (UserTeam, UserCredential, ...) act on the row
        the caller names. The lookup skips the metaclass, whose
        ``ABCMeta.register`` every abstract manager inherits.
        """
        return any("register" in vars(base) for base in manager_class.__mro__)

    @property
    def broadcast(self) -> "SubscriptionBus":
        """The worker's subscription bus (Valkey, or in-process), read on
        each use: the app's lifespan replaces it when it starts and stops."""
        return subscription_bus()

    def _authenticated_manager(
        self, manager_class: Type[ManagerContract], info: Info
    ) -> Tuple[ManagerContract, str]:
        """Resolve the requester from ``info`` and build an authenticated manager.

        Shared preamble for every CRUD mutation resolver: extracts the GraphQL
        context, requires a ``requester_id`` (raising the same auth error the
        per-resolver code raised when absent), and constructs ``manager_class``
        bound to the model registry and requester. Returns
        ``(manager, requester_id)``.
        """
        context = self._get_context_from_info(info)
        requester_id = context.get("requester_id")
        if not requester_id:
            raise Exception(
                "Unable to authenticate user for GraphQL query - no requester_id found in context"
            )
        manager = manager_class(
            model_registry=self.model_registry, requester_id=requester_id
        )
        return manager, requester_id

    def _announce_writes(self, manager_class: Type[ManagerContract]) -> None:
        """Announce committed writes to ``manager_class``'s table on the
        channels its subscriptions listen on (see ``announce``)."""
        try:
            # Not on SchemaModelSource: a schema can be built from a source
            # with no database, and then nothing is announced.
            base = getattr(self.model_registry, "database_manager").Base
            table = manager_class.Model.DB(base).__tablename__
        except Exception as e:
            logger.debug(f"No table to announce for {manager_class.__name__}: {e}")
            return
        announce_table(table, _event_channel_base(manager_class))

    async def _publish_mutation_event(
        self,
        channel_base: str,
        action: str,
        verb: str,
        *,
        result: Any = _UNSET,
        entity_id: Any = _UNSET,
    ) -> None:
        """Publish one CRUD mutation event on the broadcast bus, now.

        The resolvers no longer call it: writes are announced when they
        commit (``announce``), so a rolled-back write announces nothing. It
        stays for publishing an event directly. The event is published on
        ``f"{channel_base}_{action}"`` with ``action`` the past-tense verb
        (``created``/``updated``/``deleted``) echoed in the message body; ``verb``
        is the present-tense verb used only in the failure log line. The body
        names the row by ``id`` only: create/update pass ``result`` (its id is
        taken), delete passes ``entity_id``. Broadcast failures are swallowed
        and logged, never propagated.
        """
        try:
            # The id only: a subscriber re-reads the row as itself
            # (``_event_as_seen_by``). The whole row once went on the bus
            # (secrets included), and as model_dump() its datetimes failed
            # json.dumps, so no created or updated event was ever published.
            if result is not _UNSET:
                entity_id = (
                    result.get("id")
                    if isinstance(result, dict)
                    else getattr(result, "id", None)
                )
            await self.broadcast.publish(
                f"{channel_base}_{action}", event_message(action, entity_id)
            )
        except Exception as e:
            logger.log("SQL", f"Failed to broadcast {verb} event: {e}")

    def _add_create_mutation_resolver(
        self,
        field_name: str,
        return_type: Type,
        manager_class: Type[ManagerContract],
        input_type: Type,
    ) -> None:
        """Add a mutation resolver for creating items"""

        async def resolver(input: input_type, info: Info) -> return_type:  # type: ignore[valid-type]
            try:
                manager, _ = self._authenticated_manager(manager_class, info)
                data = self._convert_input_to_dict(input)

                # Call manager.create with same signature as REST API
                if self._is_self_scoped(manager_class):
                    result = manager_class.register(
                        data, model_registry=self.model_registry
                    )
                else:
                    result = manager.create(**data)

                return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
            except Exception as e:
                logger.error(f"Error in {field_name} resolver: {e}")
                raise

        self._mutation_fields[field_name] = _versioned_field(resolver, manager_class)

    def _add_batch_create_mutation_resolver(
        self,
        field_name: str,
        manager_class: Type[ManagerContract],
        input_type: Type,
    ) -> None:
        """A mutation creating many items, each as REST's batch create does
        (SFO #17): an item that fails is answered in its outcome and the
        rest go on; at most ``MAX_BATCH_SIZE`` items."""
        from zephyrex.pydantic2.fastapi.limits import MAX_BATCH_SIZE
        from zephyrex.pydantic2.fastapi.routes import _create_batch_item

        async def resolver(
            input: List[input_type], info: Info  # type: ignore[valid-type]
        ) -> List[BatchCreateOutcome]:
            if len(input) > MAX_BATCH_SIZE:
                raise GraphQLError(
                    f"A batch names at most {MAX_BATCH_SIZE} items, got {len(input)}"
                )
            manager, _ = self._authenticated_manager(manager_class, info)
            return [
                _batch_outcome(
                    _create_batch_item(
                        manager, index, self._convert_input_to_dict(item), {}
                    )[0]
                )
                for index, item in enumerate(input)
            ]

        self._mutation_fields[field_name] = _versioned_field(resolver, manager_class)

    def _add_update_mutation_resolver(
        self,
        field_name: str,
        return_type: Type,
        manager_class: Type[ManagerContract],
        input_type: Type,
    ) -> None:
        """Add a mutation resolver for updating items"""
        # Special handling for user update mutations - users can only update themselves
        if self._is_self_scoped(manager_class):

            async def user_update_resolver(
                input: input_type,  # type: ignore[valid-type]
                info: Info,
                if_match: Optional[str] = None,
            ) -> return_type:  # type: ignore[valid-type]
                try:
                    manager, requester_id = self._authenticated_manager(
                        manager_class, info
                    )
                    data = self._convert_input_to_dict(input)

                    # For users, always update the requester (no ID parameter allowed)
                    with _mutation_precondition(manager, requester_id, if_match):
                        result = manager.update(requester_id, **data)

                    return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    raise

            self._mutation_fields[field_name] = _versioned_field(
                user_update_resolver, manager_class
            )
        else:

            async def resolver(
                id: str,
                input: input_type,  # type: ignore[valid-type]
                info: Info,
                if_match: Optional[str] = None,
            ) -> return_type:  # type: ignore[valid-type]
                try:
                    manager, _ = self._authenticated_manager(manager_class, info)
                    data = self._convert_input_to_dict(input)

                    # Call manager.update with same signature as REST API
                    with _mutation_precondition(manager, id, if_match):
                        result = manager.update(id, **data)

                    return self._apply_field_acl(manager, result)  # type: ignore[no-any-return]
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    raise

            self._mutation_fields[field_name] = _versioned_field(
                resolver, manager_class
            )

    def _add_delete_mutation_resolver(
        self, field_name: str, manager_class: Type[ManagerContract]
    ) -> None:
        """Add a mutation resolver for deleting items"""
        # Special handling for user delete mutations - users can only delete themselves
        if self._is_self_scoped(manager_class):

            async def user_delete_resolver(
                info: Info, if_match: Optional[str] = None
            ) -> bool:
                try:
                    manager, requester_id = self._authenticated_manager(
                        manager_class, info
                    )

                    # For users, always delete the requester (no ID parameter allowed)
                    with _mutation_precondition(manager, requester_id, if_match):
                        manager.delete(id=requester_id)

                    return True
                except GraphQLError:
                    # A refused precondition is an error, not a quiet false.
                    raise
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    return False

            self._mutation_fields[field_name] = _versioned_field(
                user_delete_resolver, manager_class
            )
        else:

            async def resolver(
                id: str, info: Info, if_match: Optional[str] = None
            ) -> bool:
                try:
                    manager, _ = self._authenticated_manager(manager_class, info)

                    # Call manager.delete with same signature as REST API
                    with _mutation_precondition(manager, id, if_match):
                        manager.delete(id=id)

                    return True
                except GraphQLError:
                    # A refused precondition is an error, not a quiet false.
                    raise
                except Exception as e:
                    logger.error(f"Error in {field_name} resolver: {e}")
                    return False

            self._mutation_fields[field_name] = _versioned_field(
                resolver, manager_class
            )

    def _add_subscription_resolver(
        self,
        field_name: str,
        manager_class: Type[ManagerContract],
        action: str,
    ) -> None:
        """Add a subscription to one model's ``action`` events (``created``,
        ``updated`` or ``deleted``).

        The subscriber must be authenticated, and receives only what it could
        read itself: each event is re-read as the subscriber (a created or
        updated row through the manager's ``get``, with the field ACL; a
        deleted one through the requester-scoped read that includes deleted
        rows) and dropped when that read refuses or finds nothing. The
        resolver once took no requester at all and streamed each published
        payload as it was; it listened on a channel nothing published to, so
        nothing reached it until the channels were aligned.
        """

        async def resolver(info: Info) -> AsyncGenerator[str, None]:
            # Before subscribing: an unauthenticated request gets an error,
            # not a stream.
            manager, requester_id = self._authenticated_manager(manager_class, info)
            channel = f"{_event_channel_base(manager_class)}_{action}"
            async with self.broadcast.subscribe(channel) as messages:
                async for message in messages:
                    entity_id = _event_entity_id(message)
                    if entity_id is None:
                        continue
                    seen = await call_off_loop(
                        self._event_as_seen_by, manager, action, entity_id
                    )
                    if seen is None:
                        continue
                    # The requester was resolved once, when it subscribed: a
                    # session revoked or an account deactivated since must
                    # not keep receiving what that user id may read.
                    live = await call_off_loop(
                        self._still_authenticated, info, requester_id
                    )
                    if not live:
                        raise GraphQLError(
                            "Unable to authenticate user for GraphQL "
                            "subscription - the credentials are no longer valid"
                        )
                    yield json.dumps(seen)

        self._subscription_fields[field_name] = strawberry.subscription(resolver)

    def _still_authenticated(self, info: Info, requester_id: str) -> bool:
        """Whether the credentials a subscription connected with still name
        ``requester_id``: re-checked as at connect (an API key, else the
        auth provider, which refuses invalid and revoked sessions and
        inactive or deleted users), from the upgrade's headers or else the
        connection_init payload. Not the context's cached requester."""
        ctx = getattr(info, "context", None)
        if not isinstance(ctx, dict):
            return False
        resolved: Optional[str] = None
        request = ctx.get("request")
        headers = getattr(request, "headers", None)
        if headers is not None and (
            headers.get("authorization") or headers.get("x-api-key")
        ):
            resolved = self._requester_from_credentials(
                headers.get("authorization"), headers.get("x-api-key"), None
            )
        else:
            params = ctx.get("connection_params")
            if isinstance(params, dict):
                resolved = self._requester_from_credentials(
                    _credential(params, "Authorization"),
                    _credential(params, "X-API-Key"),
                    None,
                )
        return resolved is not None and str(resolved) == str(requester_id)

    def _event_as_seen_by(
        self, manager: Any, action: str, entity_id: str
    ) -> Optional[Dict[str, Any]]:
        """The event as ``manager``'s requester may see it, or ``None``."""
        try:
            if action == "deleted":
                rows = manager.DB.list(
                    requester_id=manager.requester.id,
                    model_registry=self.model_registry,
                    return_type="db",
                    filters=[manager.DB.id == entity_id],
                    include_deleted=True,
                    limit=1,
                )
                return {"action": action, "id": entity_id} if rows else None
            row = self._apply_field_acl(manager, manager.get(id=entity_id))
        except Exception as error:
            # Not found, not permitted, or unreadable: not this subscriber's.
            logger.debug(f"Subscription event {action} {entity_id} withheld: {error}")
            return None
        if row is None:
            return None
        data = row.model_dump(mode="json") if hasattr(row, "model_dump") else row
        return {"action": action, "data": data}

    def _convert_filter_to_params(self, filter_obj: Optional[Any]) -> Dict[str, Any]:
        """Convert filter object to search parameters"""
        if not filter_obj:
            return {}

        params: Dict[str, Any] = {}
        for attr_name in dir(filter_obj):
            if not attr_name.startswith("_"):
                value = getattr(filter_obj, attr_name)
                if value is not None:
                    params[attr_name] = value

        return params

    def _get_context_from_info(self, info: Info) -> Dict[str, Any]:
        """Extract context from GraphQL Info object"""
        context: Dict[str, Any] = {}
        requester_id: Optional[str] = None

        if info and hasattr(info, "context"):
            ctx = info.context

            # Only extract clean context data, avoid FastAPI internals
            if isinstance(ctx, dict):
                # Extract only safe context fields
                for key, value in ctx.items():
                    if key not in ["request", "background_tasks", "response"]:
                        context[key] = value
                        if key == "requester_id":
                            requester_id = value

            # Try to get requester_id from FastAPI request if not found
            if not requester_id:
                request: Optional[Any] = None

                # Try different ways to get the request
                if hasattr(ctx, "request"):
                    request = ctx.request
                elif isinstance(ctx, dict) and "request" in ctx:
                    request = ctx["request"]

                if request:
                    # Check if request has user information
                    if hasattr(request, "state") and hasattr(request.state, "user"):
                        user = request.state.user
                        if hasattr(user, "id"):
                            requester_id = user.id

                    # Fallback: try to authenticate from Authorization header or API key
                    elif hasattr(request, "headers"):
                        requester_id = self._requester_from_credentials(
                            request.headers.get("authorization"),
                            request.headers.get("x-api-key"),
                            request,
                        )

            # A websocket's credentials may come in its connection_init
            # payload instead (browsers cannot set websocket headers),
            # checked exactly as headers are. Never from a query string.
            params = ctx.get("connection_params") if isinstance(ctx, dict) else None
            if not requester_id and isinstance(params, dict):
                requester_id = self._requester_from_credentials(
                    _credential(params, "Authorization"),
                    _credential(params, "X-API-Key"),
                    None,
                )

        # Set requester_id in context if found
        if requester_id:
            context["requester_id"] = requester_id

        return context

    def _requester_from_credentials(
        self, authorization: Any, api_key: Any, request: Any
    ) -> Optional[str]:
        """The requester an API key or an ``Authorization`` value names, or
        ``None``. An API key is checked first (system entities); a JWT goes
        through the auth provider, which refuses invalid and revoked tokens."""
        if api_key:
            from zephyrex.lib.InboundSecurity import resolve_principal_from_api_key

            resolved = resolve_principal_from_api_key(api_key)
            return str(resolved) if resolved is not None else None
        if not authorization or not self.model_registry:
            return None
        try:
            from zephyrex.lib.AuthProvider import get_auth_provider

            user = get_auth_provider().auth(
                model_registry=self.model_registry,
                authorization=authorization,
                request=request,
            )
        except Exception as e:
            logger.log("SQL", f"Failed to authenticate user from GraphQL context: {e}")
            return None
        return getattr(user, "id", None) if user else None

    def _convert_input_to_dict(self, input_obj: Any) -> Dict[str, Any]:
        """Convert input object to dictionary, converting camelCase keys to snake_case for Python/Pydantic compatibility"""
        if hasattr(input_obj, "model_dump"):
            data = input_obj.model_dump(exclude_none=True)
        elif hasattr(input_obj, "__dict__"):
            # Convert from input object, excluding None values
            data: Dict[str, Any] = {}  # type: ignore[no-redef]
            for k, v in input_obj.__dict__.items():
                if v is not None and not k.startswith("_"):
                    data[k] = v
        else:
            return {}

        # Convert camelCase keys to snake_case for Python/Pydantic compatibility
        result: Dict[str, Any] = {}
        for key, value in data.items():
            # Convert camelCase to snake_case
            snake_key = Naming.snakecase(key)
            result[snake_key] = value

        return result

    def _get_input_type(self, model_class: Type[BaseModel], kind: str) -> Type:
        """Get or create the ``kind`` input type for a model.

        ``kind`` is ``"Create"`` or ``"Update"``: when the model declares a
        matching nested class it is converted directly, otherwise a simple
        placeholder input type is synthesized to avoid complex dependencies.
        """
        if hasattr(model_class, kind):
            return self._convert_pydantic_to_input(getattr(model_class, kind))
        return self._create_simple_input_type(model_class, kind)

    def _convert_pydantic_to_input(self, pydantic_model: Type[BaseModel]) -> Type:
        """Convert Pydantic model to Strawberry input type"""
        # For now, return a simple placeholder
        return self._create_simple_input_type(pydantic_model, "Input")

    def _create_simple_input_type(
        self, model_class: Type[BaseModel], suffix: str = "Input"
    ) -> Type:
        """Create a simple input type to avoid complex dependencies"""
        input_name = f"{model_class.__name__}{suffix}"

        # Get fields from the model
        annotations: Dict[str, Type] = {}
        for field_name, field_info in model_class.model_fields.items():
            field_type = field_info.annotation
            # Skip read-only fields for input types
            if field_name in [
                "id",
                "created_at",
                "updated_at",
                "created_by_user_id",
                "updated_by_user_id",
                "deleted_at",
                "deleted_by_user_id",
            ]:
                continue

            # Convert field type to optional GraphQL type
            gql_type = self._convert_python_type_to_gql(field_type)
            if not self._is_already_optional(gql_type):
                gql_type = Optional[gql_type]
            # Convert snake_case field names to camelCase for GraphQL input types
            gql_field_name = convert_field_name(field_name)
            annotations[gql_field_name] = gql_type

        # Always add at least one field to avoid empty input type error
        if not annotations:
            annotations["_dummy"] = Optional[str]  # type: ignore[assignment]

        # Create the input type class with proper annotations
        input_fields: Dict[str, Any] = {}
        for field_name, field_type in annotations.items():
            input_fields[field_name] = strawberry.field(
                default=None, description=f"Optional {field_name}"
            )

        # Create input class dynamically with all fields defaulting to None
        input_class = type(input_name, (), input_fields)
        input_class.__annotations__ = annotations

        return strawberry.input(input_class)

    def _create_query_type(self) -> Type:
        """Create Query type with all query fields"""
        fields: Dict[str, Any] = self._query_fields.copy()

        # Add a default field if no fields were generated
        if not fields:

            @strawberry.field
            def hello() -> str:
                return "Hello from GraphQL!"

            fields["hello"] = hello

        # Create the Query class dynamically
        Query = type("Query", (), fields)
        return strawberry.type(Query)

    def _create_mutation_type(self) -> Type:
        """Create Mutation type with all mutation fields"""
        fields: Dict[str, Any] = self._mutation_fields.copy()

        # Add a default field if no fields were generated
        if not fields:

            @strawberry.field
            def noop() -> str:
                return "No mutations available"

            fields["noop"] = noop

        # Create the Mutation class dynamically
        Mutation = type("Mutation", (), fields)
        return strawberry.type(Mutation)

    def _create_subscription_type(self) -> Type:
        """Create Subscription type with all subscription fields"""
        fields: Dict[str, Any] = self._subscription_fields.copy()

        # Add a default field if no fields were generated
        if not fields:

            @strawberry.subscription
            async def noop() -> AsyncGenerator[str, None]:
                yield "No subscriptions available"

            fields["noop"] = noop

        # Create the Subscription class dynamically
        Subscription = type("Subscription", (), fields)
        return strawberry.type(Subscription)

    def _analyze_model_relationships(self, model_class: Type[BaseModel]) -> None:
        """Analyze a model's relationships and register them."""
        if model_class in self._analyzed_models:
            return

        self._analyzed_models.add(model_class)

        # Analyze fields for references
        for field_name, field_info in model_class.model_fields.items():
            field_type = field_info.annotation

            field_type = unwrap_optional(field_type)

            # Check for foreign key relationships (fields ending with _id)
            if is_reference_field_name(field_name):
                # Try to find the corresponding model
                base_field_name = reference_relationship_name(field_name)

                # Debug logging for UserTeamModel
                if "UserTeam" in model_class.__name__:
                    logger.debug(
                        f"UserTeamModel field: {field_name} -> base_field_name: {base_field_name}"
                    )
                    logger.debug(
                        f"Available fields: {list(model_class.model_fields.keys())}"
                    )

                # Look for a corresponding object field
                if base_field_name in model_class.model_fields:
                    object_field_type: Type = model_class.model_fields[  # type: ignore[assignment]
                        base_field_name
                    ].annotation

                    # Extract the actual model type
                    object_field_type = unwrap_optional(object_field_type)

                    if self._is_pydantic_model(object_field_type):
                        # Register forward relationship
                        if model_class not in self._forward_relationships:
                            self._forward_relationships[model_class] = {}
                        self._forward_relationships[model_class][
                            base_field_name
                        ] = object_field_type

                        # Register reverse relationship
                        if object_field_type not in self._reverse_relationships:
                            self._reverse_relationships[object_field_type] = {}

                        # Generate plural field name for reverse relationship
                        model_name = model_class.__name__.removesuffix("Model")
                        reverse_field_name = inflection.plural(
                            Naming.snakecase(model_name)
                        )

                        self._reverse_relationships[object_field_type][
                            reverse_field_name
                        ] = (model_class, base_field_name)
                        logger.debug(
                            f"Registered reverse relationship: {object_field_type.__name__}.{reverse_field_name} "
                            f"-> List[{model_class.__name__}] (via {base_field_name}_id)"
                        )

    def _is_pydantic_model(self, field_type: Any) -> bool:
        """Check if a type is a Pydantic model."""
        return _type_introspector.is_pydantic_model(field_type)

    def _get_type_name_for_model(self, model_class: Type[BaseModel]) -> str:
        """Get the GraphQL type name for a model."""
        base_name = model_class.__name__.removesuffix("Model")

        # Check if this is from an extension and add prefix to avoid collisions
        module_parts = model_class.__module__.split(".")
        if len(module_parts) > 1 and module_parts[0] == "extensions":
            # For extension models, prefix with the extension name
            extension_name = module_parts[1]
            return f"{extension_name.title()}{base_name}Type"
        else:
            return f"{base_name}Type"

    def _get_or_create_type(self, model_class: Type[BaseModel]) -> Any:
        """Get or create a GraphQL type with lazy resolution for circular dependencies."""
        if model_class in self._type_registry:
            return self._type_registry[model_class]

        # For circular dependencies, we need to create the type immediately
        # This will recursively create any dependent types
        return self._create_gql_type_from_model(model_class)

    def _get_manager_for_model(self, model_class: Type[BaseModel]) -> Optional[Type]:
        """Find the manager class for a given model."""
        # Look through model relationships
        for relationship in self.model_registry.model_relationships:
            if len(relationship) == 3:
                rel_model, _, manager_class = relationship
            elif len(relationship) >= 4:
                rel_model, _, _, manager_class = relationship[:4]
            else:
                continue
            if rel_model == model_class:
                return manager_class  # type: ignore[no-any-return]

        return None

    def _reverse_nav_loader_store(self, info: Info) -> Dict[Any, "RequestDataLoader"]:
        """Return the per-request cache of reverse-navigation DataLoaders.

        The cache lives on the shared GraphQL request context so that every
        parent object resolving the same reverse field in one request shares a
        single DataLoader, whose ``load(key)`` calls coalesce into one batched
        query. Production contexts (built by the FastAPI ``context_getter``) are
        always dicts; for any non-dict context we fall back to a throwaway store
        — results are still correct, only cross-parent coalescing is skipped.
        """
        ctx = getattr(info, "context", None)
        if isinstance(ctx, dict):
            store = ctx.get(_REVERSE_NAV_LOADER_KEY)
            if store is None:
                store = {}
                ctx[_REVERSE_NAV_LOADER_KEY] = store
            return store
        return {}

    def _get_reverse_nav_dataloader(
        self,
        info: Info,
        source_model: Type[BaseModel],
        source_field: str,
        foreign_key_field: str,
        manager_class: Any,
        requester_id: str,
        limit: int,
        offset: int,
    ) -> "RequestDataLoader":
        """Get (or lazily build) the per-request DataLoader for one reverse
        relationship.

        The DataLoader's ``batch_load_fn`` issues one
        ``manager.list(<fk> IN (keys), per_partition=(<fk>, limit, offset))``
        query: the database returns each parent's page (at most ``limit``
        children in id order, after its first ``offset``), never every child
        of every parent. The window counts only rows the requester may view,
        so hidden or deleted children take no slot; the rows are then
        bucketed by foreign key and the field ACL applied.
        """
        store = self._reverse_nav_loader_store(info)
        # ``limit``/``offset`` are part of the key: they are identical across
        # every sibling parent in a single query (GraphQL field arguments do not
        # vary per list item), so distinct argument combinations get distinct
        # loaders/batches while a single query still collapses to one batch.
        cache_key = (source_model.__name__, source_field, requester_id, limit, offset)
        existing = store.get(cache_key)
        if existing is not None:
            return existing

        model_registry = self.model_registry
        manager_ref = self

        def batch_load(keys: Sequence[Hashable]) -> List[List[Any]]:
            from zephyrex.logic.AbstractLogicManager.models import FieldComparison

            key_list = list(keys)
            manager = manager_class(
                model_registry=model_registry, requester_id=requester_id
            )
            # One query for every parent's page at once.
            rows = manager.list(
                filters=[
                    FieldComparison(source_model, foreign_key_field, "in", key_list)
                ],
                per_partition=(foreign_key_field, limit, offset),
            )
            buckets: Dict[Hashable, List[Any]] = {key: [] for key in key_list}
            for row in rows:
                fk_value = getattr(row, foreign_key_field, None)
                bucket = buckets.get(fk_value)
                if bucket is not None:
                    bucket.append(row)
            # Field ACL after bucketing: it copies rows, and filters a dict row
            # (not a model) into a new dict, so bucket on the originals.
            return [
                list(manager_ref._apply_field_acl(manager, buckets[key]))
                for key in key_list
            ]

        loader = RequestDataLoader(batch_load)
        store[cache_key] = loader
        return loader

    def _get_forward_nav_dataloader(
        self,
        info: Info,
        target_model: Type[BaseModel],
        manager_class: Any,
        requester_id: str,
    ) -> "RequestDataLoader":
        """Get (or lazily build) the per-request DataLoader that loads
        ``target_model`` rows by id.

        One ``manager.list(id IN (keys))`` per request and target model, so
        every sibling resolving a reference to the same model shares a batch;
        rows the requester may not view come back as ``None``.
        """
        store = self._reverse_nav_loader_store(info)
        cache_key = ("forward", target_model.__name__, requester_id)
        existing = store.get(cache_key)
        if existing is not None:
            return existing

        model_registry = self.model_registry
        manager_ref = self

        def batch_load(keys: Sequence[Hashable]) -> List[Any]:
            from zephyrex.logic.AbstractLogicManager.models import FieldComparison

            key_list = list(keys)
            manager = manager_class(
                model_registry=model_registry, requester_id=requester_id
            )
            rows = manager.list(
                filters=[FieldComparison(target_model, "id", "in", key_list)],
                limit=len(key_list),
            )
            by_id = {getattr(row, "id", None): row for row in rows}
            return [
                manager_ref._apply_field_acl(manager, by_id.get(key))
                for key in key_list
            ]

        loader = RequestDataLoader(batch_load)
        store[cache_key] = loader
        return loader

    def _create_forward_navigation_resolver(
        self,
        target_model: Type[BaseModel],
        field_name: str,
        return_type: Any,
    ) -> Callable:
        """Create a resolver that loads the row a reference points at."""
        manager_ref: "GraphQLManager" = self
        foreign_key_field = f"{field_name}_id"

        async def resolver(self, info: Info):
            foreign_key = getattr(self, foreign_key_field, None)
            if not foreign_key:
                return None
            requester_id = manager_ref._get_context_from_info(info).get("requester_id")
            manager_class = manager_ref._get_manager_for_model(target_model)
            if not requester_id or manager_class is None:
                return None
            loader = manager_ref._get_forward_nav_dataloader(
                info, target_model, manager_class, requester_id
            )
            return await loader.load(foreign_key)

        resolver.__annotations__["return"] = return_type
        return resolver

    def _create_reverse_navigation_resolver(
        self,
        target_model: Type[BaseModel],
        source_model: Type[BaseModel],
        source_field: str,
        reverse_field_name: str,
    ) -> Callable:
        """Create a resolver for reverse navigation properties."""
        # Store the manager reference for use in the resolver
        manager_ref: "GraphQLManager" = self

        async def resolver(
            self,
            info: Info,
            limit: Optional[int] = DEFAULT_PAGE_SIZE,
            offset: Optional[int] = 0,
        ):
            # Out of range is refused before the lookup, whose errors are
            # answered with an empty list.
            page_limit, page_offset = _page(limit, offset)
            try:
                context = manager_ref._get_context_from_info(info)
                requester_id = context.get("requester_id")

                if not requester_id:
                    logger.error("No requester_id found in GraphQL context")
                    return []

                # Get the manager for the source model
                manager_class = manager_ref._get_manager_for_model(source_model)
                if not manager_class:
                    logger.error(f"No manager found for model {source_model}")
                    return []

                # Foreign key on the source (child) model pointing at this parent.
                foreign_key_field = f"{source_field}_id"

                # Route through a per-request DataLoader so that N sibling
                # parents resolving this reverse field collapse into a single
                # batched ``manager.list(<fk> IN (...))`` query instead of firing
                # one query per parent (the N+1 this fixes).
                loader = manager_ref._get_reverse_nav_dataloader(
                    info,
                    source_model,
                    source_field,
                    foreign_key_field,
                    manager_class,
                    requester_id,
                    page_limit,
                    page_offset,
                )
                results = await loader.load(self.id)

                return results

            except Exception as e:
                logger.error(
                    f"Error in reverse navigation resolver for {reverse_field_name}: {e}"
                )
                return []

        # Set the return type annotation dynamically
        source_gql_type: Type = manager_ref._get_or_create_type(source_model)
        resolver.__annotations__["return"] = List[source_gql_type]  # type: ignore[valid-type]

        return resolver

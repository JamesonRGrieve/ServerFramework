# SPDX-License-Identifier: AGPL-3.0-or-later
import base64
import binascii
import contextvars
import json
import re
import threading
import weakref
from abc import ABC
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    cast,
    ClassVar,
    Dict,
    FrozenSet,
    Generic,
    Iterator,
    List,
    Literal,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, TypeAdapter, ValidationError
from sqlalchemy import Numeric, String, and_, func, literal, or_
from sqlalchemy import cast as sql_cast
from sqlalchemy.orm import Session

from zephyrex.database.AbstractDatabaseEntity import (
    IncludePath,
    db_call,
    db_to_return_type,
    get_dto_class,
)
from zephyrex.lib.QueryBudget import record_unfiltered
from zephyrex.lib.Logging import logger
from zephyrex.lib.Preconditions import (
    PreconditionFailed,
    PreconditionRequired,
    expected_version,
    missing_is_refused,
    table_of,
)
from zephyrex.lib.TypeUnions import is_union, non_none_args
from zephyrex.lib.WriteOnly import refuse_write_only
from zephyrex.pydantic2.registry import obj_to_dict
from zephyrex.pydantic2.fastapi import AuthType, CustomRouteSpec, RouteType

from zephyrex.logic.AbstractLogicManager import related as _related
from zephyrex.logic.AbstractLogicManager.hooks import (
    HookRegistry,
    auto_register_hooks,
    call_with_hooks,
    discover_hookable_methods,
    wrap_method_with_hooks,
)
from zephyrex.logic.AbstractLogicManager.models import FieldComparison
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.AbstractLogicManager.read_memo import (
    current_read_memo,
    memo_key,
)

ModelT = TypeVar("ModelT", bound=BaseModel)
T = TypeVar("T")
ManagerT = TypeVar("ManagerT", bound="AbstractBLLManager")


class Requester(Protocol):
    """The authenticated user a manager acts for.

    At runtime this is either the ORM ``User`` row or a ``CachedRequester``.
    """

    @property
    def id(self) -> str: ...

    @property
    def email(self) -> Optional[str]: ...


class CachedRequester(BaseModel):
    """A requester rebuilt from the entity cache. Every cached user field is
    kept (``extra="allow"``); ``id`` is required so a malformed cache entry
    fails validation and falls through to the database lookup."""

    model_config = {"extra": "allow"}

    id: str
    email: Optional[str] = None


def _in_values(raw: Any, numeric: bool, boolean: bool) -> List[Any]:
    """An ``in`` filter's values: a list, or a comma-separated string (as a
    query string carries it), each read as the field's type."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    values: List[Any] = []
    for item in items:
        if isinstance(item, str):
            item = item.strip()
            if not item:
                continue
            if boolean:
                item = item.lower() in ("true", "1", "yes")
            elif numeric:
                try:
                    item = int(item)
                except ValueError:
                    try:
                        item = float(item)
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=422,
                            detail=f"'in' value {item!r} is not a number",
                        ) from exc
        values.append(item)
    return values


def field_choices(hint: Any) -> Optional[Tuple[Any, ...]]:
    """The values a Literal or enum field (Optional of one too) stores: a
    Literal's arguments, an enum's member values. None for any other type."""
    members = non_none_args(hint) if is_union(hint) else [hint]
    if len(members) != 1:
        return None
    member = members[0]
    if get_origin(member) is Literal:
        return tuple(
            arg.value if isinstance(arg, Enum) else arg for arg in get_args(member)
        )
    if isinstance(member, type) and issubclass(member, Enum):
        return tuple(item.value for item in member)
    return None


def choice_value(field_name: str, choices: Tuple[Any, ...], raw: Any) -> Any:
    """``raw`` as the allowed value it names (``"1"`` names a Literal's ``1``),
    or a 422 listing the allowed values."""
    given = raw.value if isinstance(raw, Enum) else raw
    for allowed in choices:
        if given == allowed or str(given) == str(allowed):
            return allowed
    raise HTTPException(
        status_code=422,
        detail={
            "error": f"{field_name} must be one of {list(choices)}, not {given!r}",
            "invalid_fields": [field_name],
            "allowed_values": list(choices),
        },
    )


# The operators each kind of field is filtered by. ``in`` is taken on any
# field the filter can compare.
STRING_OPS = frozenset({"eq", "neq", "inc", "sw", "ew", "in"})
NUMERIC_OPS = frozenset({"eq", "neq", "lt", "gt", "lteq", "gteq", "in"})
DATE_OPS = frozenset({"eq", "on", "before", "after", "in"})
BOOLEAN_OPS = frozenset({"eq", "in"})
# A Literal or enum of text holds one of a few words: matched whole, never
# in part (a text operator on it is refused rather than matching all).
CHOICE_TEXT_OPS = frozenset({"eq", "neq", "in"})


# Wide enough for money, explicit because MySQL's bare DECIMAL is (10, 0) and
# would round 1.5 to 2. Each dialect renders it (NUMERIC, DECIMAL).
DECIMAL_COMPARE_TYPE = Numeric(38, 10)

_DECIMAL_OPS: Dict[str, Callable[[Any, Any], Any]] = {
    "eq": lambda a, b: a == b,
    "neq": lambda a, b: a != b,
    "lt": lambda a, b: a < b,
    "gt": lambda a, b: a > b,
    "lteq": lambda a, b: a <= b,
    "gteq": lambda a, b: a >= b,
}


def decimal_conditions(field: Any, value: Dict[str, Any]) -> List[Any]:
    """Numeric comparisons on a Decimal field, whatever column holds it.

    A Decimal field is a String column (TYPE_MAPPING has no Decimal), so a
    text comparison would miss ``1.50`` against a stored ``1.5``. Both sides
    are cast to NUMERIC, the value bound as its string (no driver binds a
    Decimal the same way). A value that is not a number is a 422."""
    conditions = []
    for op, compare in _DECIMAL_OPS.items():
        raw = value.get(op)
        if raw is None:
            continue
        try:
            number = Decimal(str(raw).strip())
        except InvalidOperation as exc:
            raise HTTPException(
                status_code=422, detail=f"'{op}' value {raw!r} is not a number"
            ) from exc
        if not number.is_finite():
            raise HTTPException(
                status_code=422, detail=f"'{op}' value {raw!r} is not a number"
            )
        conditions.append(
            compare(
                sql_cast(field, DECIMAL_COMPARE_TYPE),
                sql_cast(literal(str(number), String), DECIMAL_COMPARE_TYPE),
            )
        )
    return conditions


# A ``+hh:mm`` offset sent unencoded arrives with the ``+`` decoded to a space.
_SPACED_OFFSET = re.compile(
    r"^(.+T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?) (\d{2}(?::?\d{2})?)$"
)


def as_naive_utc(moment: datetime) -> datetime:
    """``moment`` as the timestamp columns hold it: UTC, without a zone. A
    naive value is taken as UTC already."""
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def parse_datetime_filter(field_name: str, value: Any) -> Union[datetime, date]:
    """A date filter's value: a ``date`` for a bare day (``2026-06-01``), else
    a naive-UTC ``datetime``. Any ISO 8601 form parses, a browser's
    ``toISOString()`` (``...Z``) and ``+hh:mm``/``-hh:mm`` offsets included.

    Anything else is a 422 naming the field. Before, an unparsed value fell
    through and was compared with the column as text, which was silently
    wrong (``...Z`` matched nothing it should)."""
    if isinstance(value, datetime):
        return as_naive_utc(value)
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = _SPACED_OFFSET.sub(r"\1+\2", value.strip())
        try:
            if len(text) == 10:
                return date.fromisoformat(text)
            return as_naive_utc(datetime.fromisoformat(text))
        except ValueError:
            pass
    raise HTTPException(
        status_code=422,
        detail={
            "error": f"Not an ISO 8601 date or date-time: {field_name}={value!r}",
            "invalid_fields": [field_name],
        },
    )


def _start_of(moment: Union[datetime, date]) -> datetime:
    """A ``before``/``after`` bound: a bare day starts at its midnight."""
    if isinstance(moment, datetime):
        return moment
    return datetime.combine(moment, time.min)


def _filter_day(field_name: str, value: Any) -> date:
    """A date field's filter value as the day it names: a date-time is cut
    to its (UTC) day, anything unparseable is a 422."""
    moment = parse_datetime_filter(field_name, value)
    day: date = moment.date() if isinstance(moment, datetime) else moment
    return day


def _escape_like(v: object) -> str:
    """Escape LIKE/ILIKE wildcard characters (%, _) in user input."""
    s = str(v) if not isinstance(v, str) else v
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Resolved type hints are deterministic per class, so memoize them keyed on the
# class object itself. ``model_registry.apply(...)`` returns a distinct bound
# class per registry, so keying on that resolved class keeps different applied
# models from colliding while collapsing the per-list/search/count
# ``get_type_hints`` recomputation to one resolution per class.
# The one update call update_trusted made, as (manager, record id, the field names it named): a
# ContextVar, so concurrent requests never see another's, and matched on manager and record.
_TRUSTED_UPDATE: ContextVar[Optional[Tuple[Any, str, FrozenSet[str]]]] = ContextVar(
    "zephyrex_trusted_update", default=None
)
# The fields trusted_fields lets this manager's creates set beyond its Create schema, as
# (manager, field names): matched on the manager, so a create by another manager inside the
# scope (a hook's) still goes through its own Create schema.
_TRUSTED_CREATE: ContextVar[Optional[Tuple[Any, FrozenSet[str]]]] = ContextVar(
    "zephyrex_trusted_create", default=None
)

_type_hints_cache: Dict[type, Dict[str, Any]] = {}


def _cached_type_hints(cls: type) -> Dict[str, Any]:
    """Return ``get_type_hints(cls)``, memoized on the class object.

    Callers must treat the returned mapping as read-only — it is shared across
    calls and never copied.
    """
    hints = _type_hints_cache.get(cls)
    if hints is None:
        hints = get_type_hints(cls)
        _type_hints_cache[cls] = hints
    return hints


class _BoundModelDescriptor:
    """Descriptor providing registry-aware model access for BLL managers."""

    def __get__(self, instance, owner):
        if owner is None:
            return self

        model = getattr(owner, "_model", None)
        if model is None:
            if owner is AbstractBLLManager:
                return None
            raise AttributeError(f"{owner.__qualname__} does not have _model set!")

        if instance is None:
            return model

        return instance.model_registry.apply(model)


_entity_cache = None


def set_entity_cache(cache) -> None:
    """Install the Valkey entity cache. Called by ``EXT_DatabaseMemory.wire_framework_backends()``."""
    global _entity_cache
    _entity_cache = cache


def get_entity_cache():
    """Return the active entity cache, or None."""
    return _entity_cache


def _cache_sync_run(coro, timeout: float | None = 2):
    """Drive an async coroutine to completion from synchronous code.

    Shared source of truth for the sync->async bridge used across the
    framework (cache/BLL read-write paths, the Valkey replay-cache and
    rate-limit backends, and the audit-retention archive callback). When a
    loop is already running in the calling thread the coroutine is driven on
    a dedicated worker thread — bounded by ``timeout`` seconds, or unbounded
    when ``timeout`` is ``None`` — so it never re-enters the running loop
    (which ``asyncio.run`` forbids); otherwise it runs directly via
    ``asyncio.run``. Returns whatever the coroutine returns.

    A unit of work the caller has open is lent to the coroutine while the
    caller is sure to wait for its end (run here, or on the worker with no
    timeout; ``UnitOfWork.lent_units``): its sessions, on whichever thread,
    join the caller's transaction. With a timeout the worker runs in a
    context of its own, outside the unit, since the caller may go on
    without it.
    """
    import asyncio

    from zephyrex.database.UnitOfWork import lent_units

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop is not None and loop.is_running():
        from zephyrex.logic.BackgroundWork import run_bounded

        if timeout is None:
            context = contextvars.copy_context()
            with lent_units():
                return run_bounded(_bridged(coro, loop), None, context)
        # On a timeout the worker keeps running as tracked unowned work
        # (BackgroundWork), which shutdown waits for or counts: never waited
        # for here, or the bounded call becomes an unbounded one on this loop.
        return run_bounded(_bridged(coro, loop), timeout)
    with lent_units():
        return asyncio.run(coro)


#: The entity-cache table the requester row is kept under (manager
#: construction and ``UserManager.verify_token`` read it). It is the name
#: ``EXT_DatabaseMemory`` configures, not the users table's own name, so a
#: manager's own cache writes never touch it: :func:`evict_cached_requester`
#: does, whenever a user row is written.
REQUESTER_CACHE_TABLE = "user"


def evict_cached_requester(user_id: str) -> None:
    """Drop ``user_id``'s requester entry from the entity cache, so the next
    manager or token check reads the row afresh (a deactivated user was
    accepted until the entry's TTL ran out)."""
    cache = _entity_cache
    if cache is None:
        return
    try:
        cached = _cache_sync_run(cache.get_by_id(REQUESTER_CACHE_TABLE, user_id))
        email = cached.get("email") if isinstance(cached, dict) else None
        _cache_sync_run(
            cache.invalidate(
                REQUESTER_CACHE_TABLE, user_id, {"email": email} if email else None
            )
        )
    except Exception as exc:  # noqa: BLE001 - the cache is best effort
        logger.warning("Could not evict cached requester %s: %s", user_id, exc)


_bridge_state = threading.local()


async def _bridged(coro, blocked_loop):
    """``coro``'s result, awaited on its worker thread, recording which loop
    sits blocked waiting for it (see :func:`bridged_from_loop`)."""
    _bridge_state.blocked_loop = blocked_loop
    try:
        return await coro
    finally:
        _bridge_state.blocked_loop = None


def bridged_from_loop():
    """The event loop whose thread is blocked in :func:`_cache_sync_run`
    waiting on the current thread, or None. A coroutine running here must not
    hand work back to that loop: it cannot run until this thread returns."""
    return getattr(_bridge_state, "blocked_loop", None)


# How many changes one ``changes`` page holds at most, and by default.
CHANGES_LIMIT_MAX = 500
CHANGES_LIMIT_DEFAULT = 100


class Change(BaseModel):
    """One record in a ``changes`` page: as the requester reads it, and when
    it changed; ``deleted_at`` is set for a record that has been deleted."""

    record: Any
    changed_at: datetime
    deleted_at: Optional[datetime] = None


class ChangesPage(BaseModel):
    """A page of ``changes``, and the cursor for the next one (None at the end)."""

    changes: List[Change]
    next: Optional[str] = None


def _changes_cursor(changed_at: datetime, record_id: str) -> str:
    raw = json.dumps([changed_at.isoformat(), str(record_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _changes_position(cursor: str) -> Tuple[datetime, str]:
    try:
        changed_at, record_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return datetime.fromisoformat(changed_at), str(record_id)
    except (ValueError, TypeError, binascii.Error) as error:
        raise HTTPException(
            status_code=422, detail="That cursor is not one this gave"
        ) from error


def _close_quietly(session: Any) -> None:
    try:
        session.close()
    except Exception:  # noqa: BLE001 - finalizer: nothing to report to
        pass


class AbstractBLLManager(ABC, Generic[ModelT]):
    _model: ClassVar[Optional[Type[BaseModel]]] = None
    _requester: Optional[Requester] = None
    # Set by trusted(): reads stay live even inside an ``audit_reads()`` block.
    _live_only: bool = False
    # Each subclass's own hook registry, set by __init_subclass__. This one is
    # the root of them all: a hook on one of this class's own methods
    # (``hook_bll(AbstractBLLManager.create)``) runs for every manager in the
    # process, so it checks the app it acts in.
    _hook_registry: ClassVar[HookRegistry] = HookRegistry()

    # Human-readable label for 404 messages (defaults to class name if None)
    _entity_label: ClassVar[Optional[str]] = None

    _cache_disabled: ClassVar[bool] = False
    _cache_index_fields: ClassVar[Set[str]] = set()
    _cache_ttl: ClassVar[Optional[int]] = None
    _response_cache_ttl: ClassVar[Optional[int]] = None
    _response_cache_vary_on_user: ClassVar[bool] = True
    # Router configuration - can be overridden by subclasses
    endpoint_config: ClassVar[Dict[str, Any]] = {}
    custom_routes: ClassVar[Sequence[CustomRouteSpec]] = []
    nested_resources: ClassVar[Dict[str, Any]] = {}
    route_auth_overrides: ClassVar[Dict[RouteType, AuthType]] = {}

    # Manager factory configuration - can be overridden by subclasses
    factory_params: ClassVar[List[str]] = ["target_id", "target_team_id"]
    auth_dependency: ClassVar[Optional[str]] = None
    requires_root_access: ClassVar[bool] = False

    # Static class-level access, must have `model_registry.apply()` run on to be registry-sensitive.
    # Instance and class-level access via descriptor. Instances receive registry-bound models,
    # while class-level access returns the raw model for validation helpers (e.g., Model.Create).
    Model = _BoundModelDescriptor()

    @property
    def _caches_entities(self) -> bool:
        """Whether entities go through the entity cache: only for a table the
        cache is configured for, and unless the manager opts out, or its model has write-only fields (``Field(exclude=True)``)
        — a cached dump omits them, so a cache hit would return an entity
        without the secret its readers need."""
        if self._cache_disabled or any(
            field.exclude for field in self.Model.model_fields.values()
        ):
            return False
        # Only the tables the cache was configured for: others may be written
        # around the BLL, and a cached row would then go stale.
        caches = getattr(_entity_cache, "caches", None)
        return caches is None or bool(caches(self.DB.__tablename__))

    def _cache_entity(self, entity: Any, entity_id: Optional[str] = None) -> None:
        """Put ``entity`` (just created, read or written) in the entity cache
        under ``entity_id`` (default: its own id), with its index fields.
        The cache is best effort: a failure is logged, never raised."""
        cache = _entity_cache
        if cache is None or entity is None:
            return
        try:
            dto_dict = (
                entity.model_dump(mode="json")
                if hasattr(entity, "model_dump")
                else obj_to_dict(entity)
            )
            key = entity_id or dto_dict.get("id")
            if not key:
                return
            index_vals = {
                f: dto_dict.get(f)
                for f in self._cache_index_fields
                if f in dto_dict and dto_dict.get(f)
            }
            _cache_sync_run(
                cache.put(self.DB.__tablename__, key, dto_dict, index_vals or None)
            )
        except Exception as exc:  # noqa: BLE001 - the cache is best effort
            logger.debug(
                "Entity cache put failed for %s %s: %s",
                self.DB.__tablename__,
                entity_id,
                exc,
            )

    @property
    def requester(self) -> Requester:
        """The authenticated requester. Raises ``AttributeError`` when the
        manager was built without one (minimal-registry or external managers),
        so ``getattr(manager, "requester", None)`` still reads as absent."""
        if self._requester is None:
            raise AttributeError(
                f"{type(self).__name__} has no authenticated requester"
            )
        return self._requester

    @requester.setter
    def requester(self, value: Optional[Requester]) -> None:
        self._requester = value

    @property
    def optional_requester(self) -> Optional[Requester]:
        """The requester, or ``None`` for managers built without one."""
        return self._requester

    # Instance object-level database entity, will automatically have the instance's model_registry and DB context applied before return.
    @property
    def DB(self):
        """Property that returns the SQLAlchemy model class from the Pydantic Model."""
        return self.Model.DB(self.model_registry.DB.manager.Base)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """
        Automatically set up hooks when subclass is created.

        This method is called when a class inherits from AbstractBLLManager
        and sets up the hook system for the new class.
        """
        super().__init_subclass__(**kwargs)

        # Set up class-specific hook registry
        parent_registry = None
        for base in cls.__bases__:
            if hasattr(base, "_hook_registry"):
                parent_registry = base._hook_registry
                break

        cls._hook_registry = HookRegistry(parent_registry)

        # Auto-discover and wrap hookable methods
        auto_register_hooks(cls)

        # Wrap all hookable methods
        hookable_methods = discover_hookable_methods(cls)
        for method_name in hookable_methods:
            if hasattr(cls, method_name) and not hasattr(
                getattr(cls, method_name), "_original_method"
            ):
                wrapped = wrap_method_with_hooks(cls, method_name)
                setattr(cls, method_name, wrapped)

    def __init__(
        self,
        model_registry=None,
        requester_id: Optional[str] | None = None,
        target_id: Optional[str] | None = None,
        target_team_id: Optional[str] | None = None,
        parent: Optional[Any] | None = None,
    ):
        """
        Initialize the BLL manager.

        Args:
            requester_id: ID of the user making the request
            target_id: ID of the target entity for operations
            target_team_id: ID of the target team (kept for backward compatibility)
            parent: Parent manager for nested operations (optional)
            model_registry: ModelRegistry instance for accessing registry-bound models (required)
        """
        self.model_registry = model_registry
        self.requester_id = requester_id
        self.target_id: Optional[str] = target_id
        self.target_team_id: Optional[str] = target_team_id
        self._target_user = None
        self._target_team = None
        self._target: Optional[Any] = None
        self._target_loaded = False
        self._parent = parent
        self._requester = None

        minimal_registry = not model_registry or not hasattr(
            model_registry, "is_committed"
        )

        if minimal_registry:
            self._register_search_transformers()
            return

        if not model_registry.is_committed():
            raise ValueError(
                f"model_registry is required to be defined and committed in {self.__class__.__name__}."
            )

        # A public (AuthType.NONE) route builds its manager without a
        # requester: ``optional_requester`` is None and ``requester`` raises.
        # Authenticated routes never get here without one — the manager
        # factory answers 401 first.
        if not requester_id:
            self._register_search_transformers()
            return

        from zephyrex.logic.BLL_Auth import UserModel
        from zephyrex.logic.RequestAuth import remember_requester, remembered_requester

        # Read once per request for every manager it builds (RequestAuth).
        remembered = remembered_requester(requester_id)
        if remembered is not None:
            self.requester = remembered
            self._register_search_transformers()
            return

        cache = _entity_cache
        if cache is not None:
            try:
                cached_user = _cache_sync_run(
                    cache.get_by_id(REQUESTER_CACHE_TABLE, requester_id)
                )
                if cached_user is not None:
                    self.requester = CachedRequester.model_validate(cached_user)
                    remember_requester(requester_id, self.requester)
                    self._register_search_transformers()
                    return
            except Exception as error:  # the database answers instead
                logger.debug("Requester cache read failed: %s", error)

        User = UserModel.DB(self.model_registry.DB.manager.Base)

        session = self.model_registry.DB.session()
        try:
            requester_row = session.query(User).filter(User.id == requester_id).first()
        finally:
            try:
                session.close()
            except Exception as exc:
                logger.debug(
                    "Failed to close requester lookup session in %s: %s",
                    self.__class__.__name__,
                    exc,
                )
        if requester_row is None:
            raise HTTPException(
                status_code=404,
                detail=f"Requesting user with id {requester_id} not found.",
            )
        self.requester = requester_row
        remember_requester(requester_id, requester_row)

        if cache is not None:
            try:
                dto_dict = (
                    requester_row.model_dump(mode="json")
                    if hasattr(requester_row, "model_dump")
                    else obj_to_dict(requester_row)
                )
                _cache_sync_run(
                    cache.put(
                        REQUESTER_CACHE_TABLE,
                        requester_id,
                        dto_dict,
                        {f: dto_dict.get(f) for f in ("email",) if dto_dict.get(f)},
                    )
                )
            except Exception as error:  # the next request reads the database
                logger.debug("Requester cache write failed: %s", error)
        # Initialize any search transformers
        self._register_search_transformers()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close_db()
        db_manager = getattr(self.model_registry.DB, "manager", None)
        if db_manager and hasattr(db_manager, "cleanup_thread"):
            try:
                db_manager.cleanup_thread()
            except Exception as exc:
                logger.debug(
                    "Failed to cleanup database thread resources for %s: %s",
                    self.__class__.__name__,
                    exc,
                )

    @property
    def target(self) -> Any:
        """
        Lazy-loaded target record.

        Returns:
            The target entity record, loaded on first access
        """
        if not self._target_loaded and self.target_id:
            self._target = self.get(id=self.target_id)
            self._target_loaded = True
        return self._target

    @target.setter
    def target(self, value: Any) -> None:
        """
        Set target record and mark as loaded.

        Args:
            value: The target entity to set
        """
        self._target = value
        self._target_loaded = True
        if value and hasattr(value, "id"):
            self.target_id = value.id

    def related_manager(self, name: str, target_id: Optional[str] = None) -> Any:
        """The manager of what this model's ``<name>_id`` references, targeting
        ``target_id``, or else the record the current target names (none when
        there is no target). Built once per name and target; ``AttributeError``
        when the model has no such reference."""
        return _related.related_manager(self, name, target_id)

    if not TYPE_CHECKING:
        # ``manager.team`` for ``manager.related_manager("team")``. Hidden from
        # mypy: a base class answering any name would hide every misspelt one.
        def __getattr__(self, name: str) -> Any:
            if hasattr(type(self), name):
                # A property of the class raised AttributeError: let it speak.
                return object.__getattribute__(self, name)
            if _related.answers(self, name):
                return _related.related_manager(self, name)
            raise AttributeError(
                f"{type(self).__name__!r} object has no attribute {name!r}"
            )

    @property
    def target_user_id(self) -> Optional[str]:
        """
        Get target user ID for backward compatibility.

        Returns:
            The target_id if set, otherwise the requester's ID
        """
        return self.target_id if self.target_id else self.requester.id

    def _register_search_transformers(self):
        """
        Register custom search transformers for this manager.
        Override this method to register specific search transformers.

        Example:
            self.register_search_transformer('overdue', self._transform_overdue_search)
        """
        pass

    @property
    def search_transformers(self) -> Dict[str, Callable]:
        """This manager's search transformers, by search key: its own, never
        another manager's (made on first use, so a subclass ``__init__`` that
        skips ``super().__init__`` still has one)."""
        transformers: Optional[Dict[str, Callable]] = self.__dict__.get(
            "_search_transformers"
        )
        if transformers is None:
            transformers = self.__dict__["_search_transformers"] = {}
        return transformers

    def register_search_transformer(self, field_name: str, transformer: Callable):
        """
        Register a search transformer function for a specific field.

        Args:
            field_name: The name of the field or concept to transform
            transformer: A function that takes a value and returns a list of filter conditions
        """
        self.search_transformers[field_name] = transformer

    def get_field_types(self):
        """Analyzes the Model class to categorize fields by type."""
        string_fields = []
        numeric_fields = []
        date_fields = []
        boolean_fields = []

        all_annotations = _cached_type_hints(self.model_registry.apply(self.Model))
        # Get all annotations from the model
        for field_name, field_info in all_annotations.items():
            # A union field is categorized by its first non-None member.
            actual_type = field_info
            if is_union(field_info) and non_none_args(field_info):
                actual_type = non_none_args(field_info)[0]

            # A Literal or enum field filters as what it stores: text, or a
            # number (a bool member is neither).
            choices = field_choices(field_info)
            if choices:
                if all(isinstance(c, str) for c in choices):
                    string_fields.append(field_name)
                elif all(
                    isinstance(c, int) and not isinstance(c, bool) for c in choices
                ):
                    numeric_fields.append(field_name)
                continue

            # Categorize by type
            if actual_type in (str, UUID):
                string_fields.append(field_name)
            elif actual_type in (int, float):
                numeric_fields.append(field_name)
            elif actual_type == bool:
                boolean_fields.append(field_name)
            elif actual_type in (date, datetime):
                date_fields.append(field_name)

        return string_fields, numeric_fields, date_fields, boolean_fields

    def _decimal_fields(self) -> FrozenSet[str]:
        """The model's Decimal fields (Optional of one too)."""
        hints = _cached_type_hints(self.model_registry.apply(self.Model))
        found = set()
        for name, hint in hints.items():
            members = non_none_args(hint) if is_union(hint) else [hint]
            if len(members) == 1 and members[0] is Decimal:
                found.add(name)
        return frozenset(found)

    def _day_fields(self) -> FrozenSet[str]:
        """The model's ``date`` fields (Optional of one too), not datetimes:
        their column is a DATE, compared as whole days."""
        hints = _cached_type_hints(self.model_registry.apply(self.Model))
        found = set()
        for name, hint in hints.items():
            members = non_none_args(hint) if is_union(hint) else [hint]
            if len(members) == 1 and members[0] is date:
                found.add(name)
        return frozenset(found)

    def _choice_fields(self) -> Dict[str, Tuple[Any, ...]]:
        """The model's Literal and enum fields, each with its allowed values."""
        hints = _cached_type_hints(self.model_registry.apply(self.Model))
        found = {}
        for name, hint in hints.items():
            choices = field_choices(hint)
            if choices:
                found[name] = choices
        return found

    def build_search_filters(
        self,
        search_params: Dict[str, Any],
    ) -> List:
        """Build SQLAlchemy filters from search parameters. A criterion on
        a write-only field is refused (422): its matches would read the
        value out (lib/WriteOnly)."""
        refuse_write_only(
            self.Model,
            [name for name, value in search_params.items() if value is not None],
            "filter",
        )
        filters = []
        string_fields, numeric_fields, date_fields, boolean_fields = (
            self.get_field_types()
        )
        decimal_fields: FrozenSet[str] = (
            self._decimal_fields() if search_params else frozenset()
        )
        choice_fields: Dict[str, Tuple[Any, ...]] = (
            self._choice_fields() if search_params else {}
        )

        for field_name, value in search_params.items():
            # Skip processing None values
            if value is None:
                continue

            # Check if we have a custom transformer for this field
            transformer = self.search_transformers.get(field_name)
            if transformer is not None:
                custom_filters = transformer(value)
                if custom_filters:
                    if isinstance(custom_filters, list):
                        filters.extend(custom_filters)
                    else:
                        filters.append(custom_filters)
                    continue

            # If not a custom field, check if field exists in the model
            if not hasattr(self.DB, field_name):
                continue

            field = getattr(self.DB, field_name)

            if isinstance(value, dict):
                # An operator this field cannot be filtered by, or any
                # operator on a field in no category (a list, a dict), is a
                # 422 naming it. Before, it was skipped silently, so a client
                # asking for some rows got all of them.
                supported: FrozenSet[str]
                if field_name in decimal_fields:
                    supported = NUMERIC_OPS
                elif field_name in string_fields and field_name in choice_fields:
                    supported = CHOICE_TEXT_OPS
                elif field_name in string_fields:
                    supported = STRING_OPS
                elif field_name in numeric_fields:
                    supported = NUMERIC_OPS
                elif field_name in date_fields:
                    supported = DATE_OPS
                elif field_name in boolean_fields:
                    supported = BOOLEAN_OPS
                else:
                    supported = frozenset()
                given = {op for op, v in value.items() if v is not None}
                unsupported = sorted(given - supported)
                if unsupported:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "error": (
                                f"{field_name} cannot be filtered by "
                                f"{', '.join(unsupported)}"
                            ),
                            "invalid_fields": [field_name],
                            "valid_operators": sorted(supported),
                        },
                    )
                # A Literal or enum value must be one it allows.
                choices = choice_fields.get(field_name)
                if choices:
                    value = dict(value)
                    for op in ("eq", "neq"):
                        if value.get(op) is not None:
                            value[op] = choice_value(field_name, choices, value[op])
                    if value.get("in") is not None:
                        raw = value["in"]
                        items = raw.split(",") if isinstance(raw, str) else raw
                        value["in"] = [
                            choice_value(
                                field_name,
                                choices,
                                item.strip() if isinstance(item, str) else item,
                            )
                            for item in items
                            if str(item).strip()
                        ]

            # A Decimal compares as a number, not as the text its column holds.
            if isinstance(value, dict) and field_name in decimal_fields:
                conditions = decimal_conditions(field, value)
                if conditions:
                    filters.append(and_(*conditions))
                    continue

            # ``in``, on any field: one of the listed values (``?id__in=a,b``).
            if isinstance(value, dict) and value.get("in") is not None:
                filters.append(
                    field.in_(
                        _in_values(
                            value["in"],
                            field_name in numeric_fields,
                            field_name in boolean_fields,
                        )
                    )
                )
                value = {k: v for k, v in value.items() if k != "in"}
                if not any(v is not None for v in value.values()):
                    continue

            # Handle string pattern matching operations
            if field_name in string_fields and isinstance(value, dict):
                field_processed = False

                if "inc" in value and value["inc"] is not None:
                    filters.append(
                        field.ilike(f"%{_escape_like(value['inc'])}%", escape="\\")
                    )
                    field_processed = True

                if "sw" in value and value["sw"] is not None:
                    filters.append(
                        field.ilike(f"{_escape_like(value['sw'])}%", escape="\\")
                    )
                    field_processed = True

                if "ew" in value and value["ew"] is not None:
                    filters.append(
                        field.ilike(f"%{_escape_like(value['ew'])}", escape="\\")
                    )
                    field_processed = True

                if "eq" in value and value["eq"] is not None:
                    filters.append(field == value["eq"])
                    field_processed = True

                if value.get("neq") is not None:
                    filters.append(field != value["neq"])
                    field_processed = True

                if field_processed:
                    continue

            # Handle numeric comparison operators
            elif field_name in numeric_fields and isinstance(value, dict):
                conditions = []

                if "eq" in value and value["eq"] is not None:
                    conditions.append(field == value["eq"])
                if "neq" in value and value["neq"] is not None:
                    conditions.append(field != value["neq"])
                if "lt" in value and value["lt"] is not None:
                    conditions.append(field < value["lt"])
                if "gt" in value and value["gt"] is not None:
                    conditions.append(field.__gt__(value["gt"]))
                if "lteq" in value and value["lteq"] is not None:
                    conditions.append(field <= value["lteq"])
                if "gteq" in value and value["gteq"] is not None:
                    conditions.append(field >= value["gteq"])

                if conditions:
                    filters.append(and_(*conditions))
                    continue

            # A date field is a DATE column: compare it with the day itself.
            # A datetime window against it missed the day's own row (SQLite
            # keeps it as "2026-06-01", before "2026-06-01 00:00:00").
            elif field_name in date_fields and field_name in self._day_fields():
                if not isinstance(value, dict):
                    value = {"eq": value}
                day_ops = {
                    "eq": field.__eq__,
                    "on": field.__eq__,
                    "before": field.__lt__,
                    "after": field.__gt__,
                }
                conditions = [
                    compare(_filter_day(field_name, value[op]))
                    for op, compare in day_ops.items()
                    if value.get(op) is not None
                ]
                if conditions:
                    filters.append(and_(*conditions))
                continue

            # Handle date field operations
            elif field_name in date_fields and isinstance(value, dict):
                conditions = []

                def _day(moment: Union[datetime, date]) -> Any:
                    """The whole UTC day ``moment`` falls on."""
                    day = moment.date() if isinstance(moment, datetime) else moment
                    start_of_day = datetime.combine(day, time.min)
                    return and_(
                        field >= start_of_day,
                        field < start_of_day + timedelta(days=1),
                    )

                # Every value goes through one parser: any ISO 8601 form (a
                # ``Z`` or an offset normalised to naive UTC, as the columns
                # hold it), anything else a 422 naming the field.
                if value.get("before") is not None:
                    bound = parse_datetime_filter(field_name, value["before"])
                    conditions.append(field.__lt__(_start_of(bound)))
                if value.get("after") is not None:
                    bound = parse_datetime_filter(field_name, value["after"])
                    conditions.append(field.__gt__(_start_of(bound)))
                if value.get("eq") is not None:
                    conditions.append(
                        _day(parse_datetime_filter(field_name, value["eq"]))
                    )
                if value.get("on") is not None:
                    # For date equality, check for the entire day
                    # Check for SQLAlchemy date/datetime types
                    from sqlalchemy import Date, DateTime

                    if isinstance(field.type, (DateTime, Date)) or str(
                        field.type
                    ).upper() in ["DATETIME", "DATE"]:
                        conditions.append(
                            _day(parse_datetime_filter(field_name, value["on"]))
                        )

                    else:
                        # Fallback for unexpected field types
                        conditions.append(field == value["on"])

                if conditions:
                    filters.append(and_(*conditions))
                    continue

            # Handle boolean field operations
            elif field_name in boolean_fields and isinstance(value, dict):
                if "eq" in value and value["eq"] is not None:
                    filters.append(field == value["eq"])
                    continue

            # For dictionaries that weren't handled by specific patterns,
            # extract the actual values rather than passing the dict directly
            if isinstance(value, dict):
                # Skip dictionaries that don't match our expected patterns
                continue

            # Handle direct value syntax for date fields (should behave like "on")
            if field_name in date_fields:
                parsed_value = parse_datetime_filter(field_name, value)

                # Check if value is a datetime or date
                if isinstance(parsed_value, datetime):
                    # For datetime values, truncate microseconds and match exact second
                    truncated_value = parsed_value.replace(microsecond=0)
                    # Create a range from start to end of the second to handle microsecond differences
                    start_of_second = truncated_value
                    end_of_second = truncated_value + timedelta(seconds=1)
                    filters.append(
                        and_(field >= start_of_second, field < end_of_second)
                    )
                elif isinstance(parsed_value, date):
                    # For date values, create datetime range for the day
                    start_of_day = datetime.combine(parsed_value, time.min)
                    start_of_next_day = datetime.combine(
                        parsed_value + timedelta(days=1), time.min
                    )
                    filters.append(
                        and_(field >= start_of_day, field < start_of_next_day)
                    )
            # Handle direct value syntax for boolean fields
            elif field_name in boolean_fields:
                # Direct boolean values should work the same as is_true
                filters.append(field == value)
            else:
                # Handle regular exact match (for non-dict values)
                filters.append(field == value)

        return filters

    def _parse_includes(self, include: Union[List[str], str]) -> List[str]:
        """Parse includes parameter into a list of relationship names.

        Args:
            include: List of relationships or CSV string of relationships

        Returns:
            List of relationship names with validation
        """
        if not include:
            return []

        if isinstance(include, str):
            # Handle CSV string - split on commas and strip whitespace
            include_list = [name.strip() for name in include.split(",") if name.strip()]
        elif isinstance(include, list):
            # Handle list - ensure all items are strings and not empty
            include_list = [str(name).strip() for name in include if str(name).strip()]
        else:
            # Invalid type
            return []

        MAX_INCLUDE_DEPTH = 4

        validated_includes = []
        for include_name in include_list:
            if include_name and all(c.isalnum() or c in "._" for c in include_name):
                depth = include_name.count(".") + 1
                if depth <= MAX_INCLUDE_DEPTH:
                    validated_includes.append(include_name)

        return validated_includes

    def _parse_fields(self, fields: Union[List[str], str]) -> List[str]:
        """Parse fields parameter into a list of field names.

        Args:
            fields: List of field names or CSV string of field names

        Returns:
            List of field names with validation
        """
        if not fields:
            return []

        if isinstance(fields, str):
            # Handle CSV string - split on commas and strip whitespace
            fields_list = [name.strip() for name in fields.split(",") if name.strip()]
        elif isinstance(fields, list):
            # Handle list - ensure all items are strings and not empty
            fields_list = [str(name).strip() for name in fields if str(name).strip()]
        else:
            # Invalid type
            return []

        # Validate field names (basic validation for now)
        validated_fields = []
        for field_name in fields_list:
            # Basic validation: ensure it contains only alphanumeric and underscore characters
            if field_name and all(c.isalnum() or c == "_" for c in field_name):
                validated_fields.append(field_name)

        return validated_fields

    def validate_fields(
        self, fields: Optional[Union[List[str], str]]
    ) -> Optional[List[str]]:
        """``fields`` (a list or CSV) as a list of the model's fields; an unknown
        field is a 422."""
        if not fields:
            return fields  # type: ignore[return-value]

        # Parse fields - handle both CSV strings and lists
        fields_list = self._parse_fields(fields)

        if not fields_list:
            return fields_list

        # Get valid field names from the model
        valid_fields = set(self.Model.model_fields.keys())

        # Check for invalid fields
        provided_fields = set(fields_list)
        invalid_fields = provided_fields - valid_fields

        if invalid_fields:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "Invalid fields provided",
                    "invalid_fields": sorted(list(invalid_fields)),
                    "valid_fields": sorted(list(valid_fields)),
                },
            )

        return fields_list

    def _include_paths(
        self, include: Optional[Union[List[str], str]]
    ) -> List[IncludePath]:
        """The relationship paths an ``include`` (list or CSV) asks the
        database layer to load for the requester."""
        include_list = self._parse_includes(include) if include else []
        return self.resolve_include_paths(self.DB, include_list)

    def _resolve_load_only_columns(self, fields_list: List[str]) -> List[Any]:
        """Resolve field names to SQLAlchemy load_only compatible attributes."""
        mapper = getattr(self.DB, "__mapper__", None)
        if not mapper:
            return []

        mapper_attrs = getattr(mapper, "attrs", {})
        mapper_keys = (
            set(mapper_attrs.keys()) if hasattr(mapper_attrs, "keys") else set()
        )
        column_field_keys: Set[str] = set()
        if hasattr(mapper, "column_attrs"):
            try:
                column_field_keys = {prop.key for prop in mapper.column_attrs}
            except Exception:
                column_field_keys = set()
        relationship_keys: Set[str] = set()
        if hasattr(mapper, "relationships"):
            try:
                relationship_keys = set(mapper.relationships.keys())
            except Exception:
                relationship_keys = set()

        if not column_field_keys and mapper_keys:
            # Fallback: treat mapper attribute keys that are not relationships as columns
            column_field_keys = {
                key for key in mapper_keys if key not in relationship_keys
            }

        resolved: List[Any] = []
        invalid: List[str] = []
        seen: Set[str] = set()

        for field_name in fields_list:
            if field_name in mapper_keys and hasattr(self.DB, field_name):
                if field_name in column_field_keys:
                    if field_name not in seen:
                        resolved.append(getattr(self.DB, field_name))
                        seen.add(field_name)
                elif field_name in relationship_keys:
                    continue
                else:
                    invalid.append(field_name)
            else:
                invalid.append(field_name)

        # Ensure core audit fields remain available for DTO validation
        required_field_names = [
            "id",
            "created_at",
            "created_by_user_id",
            "updated_at",
            "updated_by_user_id",
        ]

        for required_name in required_field_names:
            if (
                required_name in mapper_keys
                and required_name in column_field_keys
                and hasattr(self.DB, required_name)
                and required_name not in seen
            ):
                resolved.append(getattr(self.DB, required_name))
                seen.add(required_name)

        # Ensure required fields from the Pydantic model remain available
        model_required_fields: Set[str] = set()
        model_class = getattr(self, "Model", None)
        model_fields = getattr(model_class, "model_fields", {}) if model_class else {}
        for field_name, field_info in model_fields.items():
            if hasattr(field_info, "is_required") and callable(field_info.is_required):
                if field_info.is_required():
                    model_required_fields.add(field_name)

        for required_name in model_required_fields:
            if (
                required_name in mapper_keys
                and required_name in column_field_keys
                and hasattr(self.DB, required_name)
                and required_name not in seen
            ):
                resolved.append(getattr(self.DB, required_name))
                seen.add(required_name)

        if invalid:
            raise ValueError(
                f"Invalid fields for {self.DB.__name__}: {', '.join(invalid)}"
            )

        return resolved

    @staticmethod
    def resolve_include_paths(
        model_class: Any, include_fields: List[str]
    ) -> List[IncludePath]:
        """Resolve include names (dot notation for nested relationships) to
        the relationship-key paths the database layer loads, each related row
        under the requester's own VIEW rule (``load_visible_includes``).
        Names that match no relationship are dropped with a warning.

        Args:
            model_class: SQLAlchemy model class
            include_fields: List of relationship names, supports dot notation for nested relationships

        Returns:
            Relationship-key paths, one per resolvable include
        """
        paths: List[IncludePath] = []

        # Helper: resolve a single attribute name to an actual relationship attribute
        def _resolve_relationship_attribute(cls, name):
            """Try to resolve a relationship attribute on cls for the given include name.

            Resolution strategy:
            1. If attribute exists on the class and is a relationship, return it.
            2. Inspect SQLAlchemy mapper relationships and try to match by relationship key.
            3. If not found, look for a relationship whose local FK column matches '{name}_id'.
            Returns the attribute descriptor or None.
            """
            # 1) direct attribute check
            try:
                if hasattr(cls, name):
                    candidate = getattr(cls, name)
                    if hasattr(candidate, "property") and hasattr(
                        candidate.property, "mapper"
                    ):
                        return candidate
            except Exception:
                # fall through to mapper-based resolution
                pass

            # 2) mapper-based resolution
            try:
                from sqlalchemy.inspection import inspect as sa_inspect

                mapper = sa_inspect(cls)
                # Try to find relationship by key first
                for rel in mapper.relationships:
                    if rel.key == name:
                        return getattr(cls, rel.key)

                # 3) Try to match by local foreign key column name (e.g., created_by_user -> created_by_user_id)
                fk_name = f"{name}_id"
                for rel in mapper.relationships:
                    # rel.local_columns is a set of Column objects
                    for col in getattr(rel, "local_columns", set()):
                        try:
                            col_name = getattr(col, "name", getattr(col, "key", None))
                        except Exception:
                            col_name = None
                        if col_name == fk_name or col_name == name:
                            return getattr(cls, rel.key)
                # 4) If no relationship found, but there is a FK column named fk_name, attempt to create a dynamic relationship
                #    that points to the referenced table's model. This creates a view-only relationship on the class
                #    so includes like 'created_by_user' load when only '<name>_id' exists.
                try:
                    # Try to access table column object
                    col_obj = None
                    table = getattr(cls, "__table__", None)
                    if table is not None and fk_name in table.c:
                        col_obj = table.c[fk_name]
                    else:
                        # Try InstrumentedAttribute on class
                        candidate = getattr(cls, fk_name, None)
                        if candidate is not None and hasattr(candidate, "property"):
                            # attempt to pull column from descriptor
                            cols = getattr(candidate.property, "columns", None)
                            if cols:
                                col_obj = list(cols)[0]

                    if col_obj is not None and getattr(col_obj, "foreign_keys", None):
                        # Get referenced table name from the first FK
                        fk_iter = iter(col_obj.foreign_keys)
                        first_fk = next(fk_iter, None)
                        if first_fk is not None and hasattr(first_fk, "column"):
                            ref_table = getattr(first_fk.column, "table", None)
                            ref_table_name = getattr(ref_table, "name", None)
                            if ref_table_name:
                                try:
                                    from zephyrex.lib import Naming
                                    from zephyrex.lib.Environment import inflection

                                    # Derive candidate class names (likely Pydantic model names -> SQLAlchemy model classes)
                                    singular = (
                                        inflection.singular_noun(ref_table_name)
                                        if hasattr(inflection, "singular_noun")
                                        else None
                                    )
                                    if not singular:
                                        # fallback: strip trailing 's' if present
                                        singular = (
                                            ref_table_name[:-1]
                                            if ref_table_name.endswith("s")
                                            else ref_table_name
                                        )

                                    candidate_class = (
                                        Naming.pascalcase(singular) + "Model"
                                    )
                                    # Create a view-only relationship using the candidate class name string
                                    from sqlalchemy.orm import (
                                        relationship as sa_relationship,
                                    )

                                    rel_attr = sa_relationship(
                                        candidate_class,
                                        foreign_keys=[getattr(cls, fk_name)],
                                        viewonly=True,
                                    )
                                    setattr(cls, name, rel_attr)
                                    return getattr(cls, name)
                                except Exception:
                                    # If dynamic relationship creation fails, ignore and continue
                                    pass
                except Exception:
                    # ignore any errors in dynamic relationship creation
                    pass
            except Exception:
                pass

            return None

        for field in include_fields:
            # Nested includes (e.g., 'user_teams.team.roles') walk one
            # relationship per part; a part that resolves to none drops the
            # whole path.
            current_model_class = model_class
            keys: List[str] = []
            for part in field.split("."):
                attr = _resolve_relationship_attribute(current_model_class, part)
                if attr is None:
                    logger.warning(
                        "Relationship '%s' not found on %s",
                        part,
                        current_model_class.__name__,
                    )
                    break
                keys.append(attr.property.key)
                current_model_class = attr.property.mapper.class_
            else:
                paths.append(tuple(keys))

        return paths

    @classmethod
    def as_root(cls: Type[ManagerT], model_registry: Any, **kwargs: Any) -> ManagerT:
        """This manager acting as ROOT: no permission filter. For code that
        has already checked access itself, or that runs for no user (seeding,
        jobs). Its reads are live, like anyone's; inside an ``audit_reads()``
        block they include soft-deleted rows. ``kwargs`` (``target_id``,
        ``target_team_id``, ...) go to the constructor."""
        from zephyrex.lib.Environment import env

        return cls(model_registry=model_registry, requester_id=env("ROOT_ID"), **kwargs)

    @classmethod
    def as_system(cls: Type[ManagerT], model_registry: Any, **kwargs: Any) -> ManagerT:
        """This manager acting as SYSTEM: the framework's own actor, for work
        no user asked for (deliveries, syncs, cleanups); no permission
        filter, and its reads are live."""
        from zephyrex.lib.Environment import env

        return cls(
            model_registry=model_registry, requester_id=env("SYSTEM_ID"), **kwargs
        )

    @classmethod
    def trusted(cls, model_registry: Any, **kwargs: Any) -> Any:
        """``as_root`` whose reads stay live even inside an ``audit_reads()``
        block, as do those of the managers it calls: a trusted read inside an
        audit (a restore, an admin listing) still sees only live rows."""
        manager = cls.as_root(model_registry, **kwargs)
        manager._live_only = True
        return manager

    @contextmanager
    def read_session(self) -> Iterator[Session]:
        """A session for raw SQL that ends with the block: rolled back (a read
        commits nothing) and closed, inside a request or not.
        ``with manager.read_session() as s: s.execute(text(...))``."""
        session = self.model_registry.DB.session()
        try:
            yield session
        finally:
            try:
                session.rollback()
            finally:
                session.close()

    @property
    def db(self) -> Session:
        """This manager's own database session, for queries the manager's
        methods do not cover (``self.db.execute(text(...))``).

        Every access returns the same session, so ``self.db.add(...)`` and a
        later ``self.db.commit()`` act on one transaction. The session is
        closed when the manager's ``with`` block ends, when the request that
        made it ends (``RequestSessions``), or by :meth:`close_db`; closing
        rolls back what was not committed.

        Inside an open unit of work (``DatabaseManager.unit_of_work``) it is
        the unit's session for this manager instead, whenever the manager
        was made: its writes join the unit's transaction."""
        from zephyrex.database.UnitOfWork import current_unit

        # A registry without a database manager (a bare test double) has
        # no unit to join.
        database_manager = getattr(self.model_registry, "database_manager", None)
        unit = current_unit(database_manager) if database_manager is not None else None
        if unit is not None and unit.state == "open":
            unit.check_thread()
            return unit.session_for(self, self.model_registry.DB.session)
        session = self.__dict__.get("_db_session")
        if session is None:
            session = self.model_registry.DB.session()
            self.__dict__["_db_session"] = session
            # Outside a request (an ability called from a worker thread) the
            # session ends with the manager at the latest.
            weakref.finalize(self, _close_quietly, session)
        return session  # type: ignore[no-any-return]

    def close_db(self) -> None:
        """Close the session :attr:`db` handed out, if any (rolling back what
        was not committed); the next ``db`` opens a fresh one."""
        session = self.__dict__.pop("_db_session", None)
        if session is not None:
            try:
                session.close()
            except Exception as exc:
                logger.debug("Closing %s.db failed: %s", self.__class__.__name__, exc)

    def create_validation(self, entity):
        """Override this method to add validation logic for entity creation."""
        pass

    def search_validation(self, params):
        """Override this method to add validation logic for entity search."""
        pass

    @overload
    def create(
        self, *, entities: List[Dict[str, Any]], **kwargs: Any
    ) -> List[ModelT]: ...

    @overload
    def create(self, **kwargs: Any) -> ModelT: ...

    def create(self, **kwargs: Any) -> Union[ModelT, List[ModelT]]:
        """Create one entity, or one per item of ``entities``."""
        # Handle single entity or list of entities
        if "entities" in kwargs and isinstance(kwargs["entities"], list):
            entities = kwargs.pop("entities")
            results: List[ModelT] = []
            for entity_data in entities:
                # Merge entity data with remaining kwargs; each entity runs
                # the create hooks as a single create would.
                entity_kwargs = {**kwargs, **entity_data}
                results.append(
                    call_with_hooks(
                        self,
                        "create",
                        (),
                        entity_kwargs,
                        lambda *_, **fields: self._create_single_entity(**fields),
                    )
                )
            return results
        else:
            return cast(ModelT, self._create_single_entity(**kwargs))

    # Fields a client must never be able to set on Create/Update bodies.
    # The server is the sole authority on identity and audit timestamps —
    # honouring them from the request would let a malicious or sloppy
    # caller spoof ownership and break the audit trail.
    _SERVER_CONTROLLED_AUDIT_FIELDS: ClassVar[tuple] = (
        "id",
        "created_at",
        "updated_at",
        "deleted_at",
        "created_by_user_id",
        "updated_by_user_id",
        "deleted_by_user_id",
    )

    # Per-manager opt-in: fields whose value must equal ``self.requester.id``
    # when supplied by a non-root caller. Subclasses override to lock down
    # ownership-claiming fields exposed in their ``Create`` schemas (e.g.
    # ``user_id`` on a notification). ROOT_ID and SYSTEM_ID may set these
    # fields freely so administrative imports keep working.
    _CALLER_OWNED_FIELDS: ClassVar[tuple] = ()

    @classmethod
    def _strip_server_controlled_fields(cls, kwargs: Dict[str, Any]) -> None:
        """Remove audit/identity fields a client should never be able to set."""
        for banned in cls._SERVER_CONTROLLED_AUDIT_FIELDS:
            kwargs.pop(banned, None)

    def _enforce_caller_owned_fields(self, kwargs: Dict[str, Any]) -> None:
        """Reject Create/Update calls that try to claim another user's ID.

        For each field in ``_CALLER_OWNED_FIELDS``: if the caller supplied
        a value that is not the requester's own id, the call is rejected
        with 403. ROOT_ID and SYSTEM_ID bypass this check so server-side
        imports and admin tooling can still set arbitrary owners.

        ``None`` values pass through (they fall back to the default
        target-id resolution path).
        """
        if not self._CALLER_OWNED_FIELDS:
            return
        requester = self.optional_requester
        requester_id = requester.id if requester is not None else None
        if server_side(requester_id):
            return
        for field in self._CALLER_OWNED_FIELDS:
            supplied = kwargs.get(field)
            if supplied is None:
                continue
            if supplied != requester_id:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        f"Cannot set {field}={supplied!r}: callers may only "
                        f"claim ownership for themselves"
                    ),
                )

    def _create_single_entity(self, **kwargs) -> Any:
        """Create a single entity from the fields its Create model accepts;
        anything else in ``kwargs`` never reaches the row."""
        self._strip_server_controlled_fields(kwargs)
        self._enforce_caller_owned_fields(kwargs)

        args = self.model_registry.apply(self.Model).Create(**kwargs)
        self.create_validation(args)

        # Convert arguments to dictionary, excluding unset values
        create_args = {
            k: v
            for k, v in args.model_dump(exclude_unset=True).items()
            if v is not None or k == "user_id"  # Keep user_id even if None
        }
        create_args.update(self._trusted_create_fields(kwargs, type(args)))

        # Check if the database class has a user_id column and add target_id if it does
        # Only add user_id if it wasn't explicitly set in the original kwargs
        if hasattr(self.DB, "user_id") and "user_id" not in kwargs:
            create_args["user_id"] = self.target_id

        entity = self.DB.create(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type="dto",
            override_dto=self.model_registry.apply(self.Model),
            **create_args,
        )

        if _entity_cache is not None and self._caches_entities:
            self._cache_entity(entity)

        return entity

    def get(
        self,
        include: Optional[Union[List[str], str]] | None = None,
        fields: Optional[Union[List[str], str]] | None = None,
        **kwargs,
    ) -> ModelT:
        """Get an entity with optional included relationships.

        Validates fields/includes, generates join options, delegates to
        ``DB.get``, and raises 404 when the record is not found.  Subclasses
        that need only pre- or post-processing can call ``super().get()``
        instead of reimplementing the whole pipeline.

        The 404 detail uses ``_entity_label`` (falls back to the class name).

        Args:
            include: List of relationships to include, or CSV string of relationships.
                    Supports nested relationships with dot notation (e.g., 'user_teams.team.roles')
            fields: List of specific fields to include in response, or CSV string of field names
            **kwargs: Additional parameters to pass to the database get method

        Returns:
            Entity with included relationships loaded

        Raises:
            HTTPException: 404 when the entity does not exist
        """
        from fastapi import status

        from zephyrex.database.StaticPermissions import is_root_id

        requester = self.optional_requester
        memo = current_read_memo()
        key = (
            memo_key(self, requester.id, include, fields, kwargs)
            if memo is not None and requester is not None
            else None
        )
        if memo is not None and key is not None:
            remembered = memo.answer(key)
            if remembered is not None:
                return cast(ModelT, remembered)

        entity_id = kwargs.get("id")
        cache = _entity_cache
        # The cache holds rows without their access rules, so it may answer
        # only a lookup whose outcome cannot depend on who asks: root reading
        # by id alone. Anyone else, or any extra filter (a nested route's
        # parent scope), goes through the permission-filtered query.
        if (
            cache is not None
            and self._caches_entities
            and entity_id
            and not include
            and not fields
            and set(kwargs) <= {"id", "hook_processed"}
            and is_root_id(self.requester.id)
        ):
            try:
                cached = _cache_sync_run(
                    cache.get_by_id(self.DB.__tablename__, entity_id)
                )
                if cached is not None:
                    return cast(
                        ModelT,
                        self.model_registry.apply(self.Model).model_validate(cached),
                    )
            except Exception as error:  # the database answers instead
                logger.debug(
                    "Entity cache read of %s failed: %s", self.DB.__tablename__, error
                )

        options = []

        fields_list = self.validate_fields(fields)

        if fields_list:
            from sqlalchemy.orm import load_only

            columns = self._resolve_load_only_columns(fields_list)
            if columns:
                options.append(load_only(*columns))

        db_kwargs = {k: v for k, v in kwargs.items() if k not in ["hook_processed"]}

        result = self.DB.get(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type="dto",
            override_dto=self.Model,
            options=options,
            include=self._include_paths(include),
            **db_kwargs,
        )

        if result is None:
            label = self._entity_label or self.__class__.__name__.replace("Manager", "")
            eid = kwargs.get("id") or next(
                (v for k, v in kwargs.items() if k.endswith("_id")), "unknown"
            )
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{label} with ID '{eid}' not found",
            )

        if (
            cache is not None
            and self._caches_entities
            and entity_id
            and not include
            and not fields
        ):
            self._cache_entity(result, entity_id)

        if memo is not None and key is not None:
            memo.keep(key, result)

        return cast(ModelT, result)

    def count(self, **kwargs) -> int:
        """Count entities matching the given filters."""
        kwargs.pop("hook_processed", None)
        simple = {k: v for k, v in kwargs.items() if not isinstance(v, dict)}
        complex_params = {k: v for k, v in kwargs.items() if isinstance(v, dict)}
        filters = self.build_search_filters(complex_params) if complex_params else []
        return cast(
            int,
            self.DB.count(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                filters=filters,
                **simple,
            ),
        )

    def list(
        self,
        include: Optional[Union[List[str], str]] | None = None,
        fields: Optional[Union[List[str], str]] | None = None,
        sort_by: Optional[str] | None = None,
        sort_order: Optional[str] = "asc",
        filters: Optional[List[Any]] | None = None,
        limit: Optional[int] | None = None,
        offset: Optional[int] | None = None,
        page: Optional[int] | None = None,
        page_size: Optional[int] | None = None,
        pageSize: Optional[int] | None = None,
        return_type: str = "dto",
        include_deleted: bool = False,
        per_partition: Optional[Tuple[str, int, int]] = None,
        **kwargs,
    ) -> List[ModelT]:
        """List entities with optional included relationships.

        Pagination supports negative page numbers: page=-1 returns the
        last page, page=-2 the second-to-last, etc. ``include_deleted``
        adds soft-deleted rows, still under the VIEW rule.

        ``per_partition=(field, limit, offset)`` returns at most ``limit``
        rows per value of ``field`` (each parent's children, for a batch
        loader), in id order after the first ``offset``, counted among the
        rows this read returns: one the requester may not see takes no slot.

        A call with no filter, no keyword criteria and no limit or page reads
        the whole table: inside a query scope it is reported
        (``zephyrex.lib.QueryBudget``).
        """
        if (
            not filters
            and not kwargs
            and limit is None
            and page is None
            and page_size is None
            and pageSize is None
            and per_partition is None
        ):
            record_unfiltered(self.DB.__tablename__)
        return self._query(
            include=include,
            fields=fields,
            sort_by=sort_by,
            sort_order=sort_order,
            filters=filters,
            limit=limit,
            offset=offset,
            page=page,
            page_size=page_size if page_size is not None else pageSize,
            return_type=return_type,
            params=kwargs,
            validate=self.parent_validation,
            include_deleted=include_deleted,
            partition_by=self._partition_by(per_partition),
        )

    def _partition_by(
        self, per_partition: Optional[Tuple[str, int, int]]
    ) -> Optional[Tuple[Any, int, int]]:
        """``per_partition``'s ``(field, limit, offset)`` as the database
        list's ``partition_by``: the field's column, checked (422)."""
        if per_partition is None:
            return None
        try:
            field, limit, offset = per_partition
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=422,
                detail="per_partition is (field, limit, offset)",
            )
        if not isinstance(field, str) or field not in self.DB.__table__.columns:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid per_partition field: {field!r}",
            )
        if (
            isinstance(limit, bool)
            or isinstance(offset, bool)
            or not isinstance(limit, int)
            or not isinstance(offset, int)
            or limit < 1
            or offset < 0
        ):
            raise HTTPException(
                status_code=422,
                detail="per_partition limit is 1 or more and offset 0 or more",
            )
        return (self.DB.__table__.columns[field], limit, offset)

    def changes(
        self,
        since: Optional[datetime] = None,
        after: Optional[str] = None,
        limit: int = CHANGES_LIMIT_DEFAULT,
        **kwargs: Any,
    ) -> ChangesPage:
        """What changed among the requester's records, for a sync: every record
        they may VIEW that was created, updated or deleted at or after ``since``,
        oldest change first (then by id), deleted ones included with their
        ``deleted_at`` (a tombstone, so the sync can remove its copy).

        ``after`` is the ``next`` cursor of the previous page. A record that
        changes during a sync moves to the end and comes on a later page, so
        nothing is missed. ``kwargs`` filter as ``list``'s do. The VIEW rule is
        ``list``'s: no one sees a record, deleted or not, they couldn't read.
        """
        if not 1 <= limit <= CHANGES_LIMIT_MAX:
            raise HTTPException(
                status_code=422,
                detail=f"limit is 1 to {CHANGES_LIMIT_MAX}",
            )
        stamps = [
            getattr(self.DB, name)
            for name in ("deleted_at", "updated_at", "created_at")
            if hasattr(self.DB, name)
        ]
        if not stamps:
            raise HTTPException(
                status_code=400, detail=f"{self.Model.__name__} has no change times"
            )
        changed = func.coalesce(*stamps) if len(stamps) > 1 else stamps[0]
        filters: List[Any] = []
        if since is not None:
            filters.append(changed >= since)
        if after is not None:
            at, record_id = _changes_position(after)
            filters.append(
                or_(changed > at, and_(changed == at, self.DB.id > record_id))
            )
        self.parent_validation(kwargs)
        rows = self.DB.list(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type="db",
            filters=filters,
            order_by=[changed.asc(), self.DB.id.asc()],
            limit=limit + 1,
            include_deleted=True,
            **kwargs,
        )
        more = len(rows) > limit
        rows = rows[:limit]
        dto_class = get_dto_class(self.DB, self.model_registry.apply(self.Model))
        records = db_to_return_type(
            rows, "dto", dto_class, reader=(self.requester.id, self.model_registry)
        )
        changes = []
        for row, record in zip(rows, records):
            deleted_at = getattr(row, "deleted_at", None)
            changed_at = next(
                (
                    stamp
                    for stamp in (
                        deleted_at,
                        getattr(row, "updated_at", None),
                        getattr(row, "created_at", None),
                    )
                    if stamp is not None
                )
            )
            changes.append(
                Change(record=record, changed_at=changed_at, deleted_at=deleted_at)
            )
        last = changes[-1] if changes else None
        return ChangesPage(
            changes=changes,
            next=(
                _changes_cursor(last.changed_at, rows[-1].id)
                if more and last is not None
                else None
            ),
        )

    def search(
        self,
        include: Optional[Union[List[str], str]] | None = None,
        fields: Optional[Union[List[str], str]] | None = None,
        sort_by: Optional[str] | None = None,
        sort_order: Optional[str] = "asc",
        filters: Optional[List[Any]] | None = None,
        limit: Optional[int] | None = None,
        offset: Optional[int] | None = None,
        page: Optional[int] | None = None,
        page_size: Optional[int] | None = None,
        pageSize: Optional[int] | None = None,
        **search_params,
    ) -> List[ModelT]:
        """Search entities with optional included relationships. Paged,
        sorted and shaped as :meth:`list` is (negative pages count from the
        end; an unknown ``sort_by`` is a 422)."""
        return self._query(
            include=include,
            fields=fields,
            sort_by=sort_by,
            sort_order=sort_order,
            filters=filters,
            limit=limit,
            offset=offset,
            page=page,
            page_size=page_size if page_size is not None else pageSize,
            return_type="dto",
            params=search_params,
            validate=self.search_validation,
        )

    def _query(
        self,
        *,
        include: Optional[Union[List[str], str]],
        fields: Optional[Union[List[str], str]],
        sort_by: Optional[str],
        sort_order: Optional[str],
        filters: Optional[List[Any]],
        limit: Optional[int],
        offset: Optional[int],
        page: Optional[int],
        page_size: Optional[int],
        return_type: str,
        params: Dict[str, Any],
        validate: Callable[[Dict[str, Any]], Any],
        include_deleted: bool = False,
        partition_by: Optional[Tuple[Any, int, int]] = None,
    ) -> List[ModelT]:
        """What :meth:`list` and :meth:`search` share: ``params`` split into
        equality filters (plain values) and search filters (dicts, through
        the search transformers), ``validate`` run on the equality ones, the
        page resolved (negative pages count from the end of this same
        query), the sort checked, and the rows read under the requester's
        VIEW rule as the registry's model."""
        simple_kwargs: Dict[str, Any] = {}
        complex_search_params: Dict[str, Any] = {}
        for key, value in params.items():
            if key == "hook_processed":
                continue
            if isinstance(value, dict):
                complex_search_params[key] = value
            else:
                simple_kwargs[key] = value

        validate(simple_kwargs)
        return_type = simple_kwargs.pop("return_type", return_type)

        options = []
        if fields:
            from sqlalchemy.orm import load_only

            fields_list = self.validate_fields(fields)
            if fields_list:
                columns = self._resolve_load_only_columns(fields_list)
                if columns:
                    options.append(load_only(*columns))

        order_by = None
        if sort_by:
            from sqlalchemy import asc, desc

            refuse_write_only(self.Model, [sort_by], "sort_by")
            if not hasattr(self.DB, sort_by):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": f"Invalid sort_by field: '{sort_by}'",
                        "invalid_field": sort_by,
                        "valid_fields": sorted(self.Model.model_fields.keys()),
                    },
                )
            column = getattr(self.DB, sort_by)
            ascending = (sort_order or "asc").lower() == "asc"
            order_by = [asc(column) if ascending else desc(column)]
        order_by = self._stable_order(order_by, sort_by, sort_order, partition_by)

        search_filters = self.build_search_filters(complex_search_params)
        combined_filters = filters + search_filters if filters else search_filters
        combined_filters = self._normalize_filters(combined_filters)  # type: ignore[assignment]

        if page is not None and page_size is not None:
            limit = page_size
            if page < 0:
                # The last page of this query: counted with the same filters.
                # db_call: a model column named ``count`` shadows the method.
                total = db_call(self.DB, "count")(
                    requester_id=self.requester.id,
                    model_registry=self.model_registry,
                    filters=list(combined_filters or []),
                    include_deleted=include_deleted,
                    **simple_kwargs,
                )
                total_pages = max(1, -(-total // page_size))
                offset = max(0, (total_pages + page) * page_size)
            else:
                offset = (page - 1) * page_size

        return self.DB.list(  # type: ignore[no-any-return]
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type=return_type,
            override_dto=self.model_registry.apply(self.Model),
            options=options,
            include=self._include_paths(include),
            order_by=order_by,
            limit=limit,
            offset=offset,
            filters=combined_filters,
            include_deleted=include_deleted,
            partition_by=partition_by,
            **simple_kwargs,
        )

    def _stable_order(
        self,
        order_by: Optional[List[Any]],
        sort_by: Optional[str],
        sort_order: Optional[str],
        partition_by: Optional[Tuple[Any, int, int]],
    ) -> Optional[List[Any]]:
        """The read's order made total, so paging neither repeats nor skips a
        row: creation order (``created_at``, then id) when the caller named
        no sort, by id alone on a row type with no ``created_at``, and id as
        the last tiebreak, in the sort's direction, after a sort that may not
        be unique. Without it, ``LIMIT``/``OFFSET`` ran over no ``ORDER BY``
        at all; Postgres and MySQL may return the rows in any order, query to
        query (SQLite's rowid order hid it). A partitioned read with no sort
        keeps the database's own order (the partition column, then id)."""
        identity = getattr(self.DB, "id", None)
        if identity is None:
            return order_by
        if order_by is None:
            if partition_by is not None:
                return None
            created = getattr(self.DB, "created_at", None)
            if created is None:
                return [identity.asc()]
            return [created.asc(), identity.asc()]
        if sort_by == "id":
            return order_by
        ascending = (sort_order or "asc").lower() == "asc"
        return [*order_by, identity.asc() if ascending else identity.desc()]

    def _normalize_filters(self, filters: Optional[List[Any]]) -> Optional[List[Any]]:
        if not filters:
            return filters

        normalized: List[Any] = []
        for filter_condition in filters:
            normalized.append(self._resolve_filter_condition(filter_condition))
        return normalized

    def _resolve_filter_condition(self, filter_condition: Any) -> Any:
        if isinstance(filter_condition, FieldComparison):
            column = getattr(self.DB, filter_condition.field_name)
            value = filter_condition.value
            operator = filter_condition.operator

            if operator == "eq":
                return column.is_(None) if value is None else column == value
            if operator == "ne":
                return column.is_not(None) if value is None else column != value
            if operator == "lt":
                return column < value
            if operator == "le":
                return column <= value
            if operator == "gt":
                return column > value
            if operator == "ge":
                return column >= value
            if operator == "in":
                return column.in_(value)
            if operator == "not_in":
                return (
                    column.not_in(value)
                    if hasattr(column, "not_in")
                    else ~column.in_(value)
                )
            if operator == "like":
                return column.like(_escape_like(value), escape="\\")
            if operator == "ilike":
                return column.ilike(_escape_like(value), escape="\\")
            # A client's % and _ are literal text, as for like/ilike; a
            # non-string value (JSON/ARRAY containment) is not a pattern.
            if operator == "contains":
                if isinstance(value, str):
                    return column.contains(value, autoescape=True)
                return column.contains(value)
            if operator == "startswith":
                return column.startswith(value, autoescape=isinstance(value, str))
            if operator == "endswith":
                return column.endswith(value, autoescape=isinstance(value, str))
            if operator == "is":
                return column.is_(value)
            if operator == "isnot":
                return column.is_not(value)

        return filter_condition

    def _visible_payload(self, entity: Any) -> Any:
        """The record as the requester may see it (field ACL applied), as
        JSON-ready data: the ``current`` a 412 answers with."""
        from fastapi.encoders import jsonable_encoder

        from zephyrex.pydantic2.fastapi import (
            apply_field_acl_to_payload,
            serialize_for_response,
        )

        payload = serialize_for_response(entity)
        visible = apply_field_acl_to_payload(
            payload, self, self.model_registry.apply(self.Model)
        )
        return jsonable_encoder(visible)

    def visible_current(self, id: str) -> Any:
        """The record as it now stands for the requester, JSON-ready: what a
        412 (``zephyrex.lib.Preconditions``) answers a stale write with."""
        return self._visible_payload(self.get(id=id))

    def _refuse_stale_batch(self, ids: Sequence[str]) -> None:
        """Refuse a whole batch before any write when one of its records is
        stale (412 listing every stale id) or, when If-Match is required,
        names none (428 listing them)."""
        table = table_of(self)
        if table is None:
            return
        missing: List[str] = []
        stale: List[str] = []
        current: List[Any] = []
        for entity_id in ids:
            bound, if_match = expected_version(table, entity_id)
            if not bound:
                continue
            if if_match is None:
                if missing_is_refused():
                    missing.append(entity_id)
                continue
            try:
                entity = self.get(id=entity_id)
            except HTTPException as err:
                # A record the requester cannot reach is reported per item
                # by the write itself.
                if err.status_code == 404:
                    continue
                raise
            if not if_match.matches(entity):
                stale.append(entity_id)
                current.append(self._visible_payload(entity))
        if missing:
            raise PreconditionRequired(missing_ids=missing)
        if stale:
            raise PreconditionFailed(current, stale_ids=stale)

    def update(self, id: str, **kwargs) -> ModelT:
        """Update an entity by ID.

        A request that names the record's version (If-Match, bound by the
        HTTP layer through ``zephyrex.lib.Preconditions``) is refused by the
        database write when the record has moved on since.
        """
        # Drop audit/identity fields from the inbound payload. Server-managed
        # bookkeeping (updated_at, updated_by_user_id, etc.) must not be
        # client-controllable.
        self._strip_server_controlled_fields(kwargs)
        self._enforce_caller_owned_fields(kwargs)
        entity_before = self.get(id=id)
        trusted = _TRUSTED_UPDATE.get()
        # Trusted only for the very call update_trusted made: this manager, this record. A plain
        # update running concurrently (another context) or nested in it (a hook updating another
        # record) still goes through the Update schema.
        if trusted is not None and trusted[0] is self and trusted[1] == id:
            logger.debug("Trusted update of entity with ID: %s", id)
            # Only what the trusted caller named is written; a field a hook adds is dropped, as the
            # Update schema drops it on a plain update.
            update_args = self._validated_against_model(
                entity_before,
                {name: value for name, value in kwargs.items() if name in trusted[2]},
            )
        else:
            logger.debug("Updating entity with ID: %s", id)
            try:
                args = self.model_registry.apply(self.Model).Update(**kwargs)
            except ValidationError as e:
                raise HTTPException(
                    status_code=422,
                    detail={"message": "Validation error", "details": e.errors()},
                )
            # Convert arguments to dictionary, excluding unset values
            update_args = {k: v for k, v in args.model_dump(exclude_unset=True).items()}
        return self._write_update(id, update_args, entity_before)

    @contextmanager
    def trusted_fields(self, *names: str) -> Iterator[None]:
        """Let this manager's creates inside the block set the named model
        fields too, beyond its ``Create`` schema (the client's view, which
        drops every field it doesn't declare). For a ``create`` override that
        fills fields the caller doesn't send::

            def create(self, **kwargs):
                kwargs["chat_id"] = self._chat_of(kwargs)
                with self.trusted_fields("chat_id"):
                    return super().create(**kwargs)

        Each named value is validated against the full model's field (422
        otherwise; a name that is no field of the model is a 422 too).
        Server-managed fields (audit, identity) are still stripped, and
        caller-owned fields still checked. Name only fields the code sets
        itself, never ones taken from a client's payload."""
        token = _TRUSTED_CREATE.set((self, frozenset(names)))
        try:
            yield
        finally:
            _TRUSTED_CREATE.reset(token)

    def create_trusted(self, **kwargs: Any) -> Any:
        """``create`` that may also set model fields its ``Create`` schema
        doesn't declare (:meth:`trusted_fields` for every such field given),
        for server-side code calling a manager directly; the counterpart of
        :meth:`update_trusted`. Never call it with a client's payload, and
        never expose it through a route."""
        create_fields = set(self.model_registry.apply(self.Model).Create.model_fields)
        with self.trusted_fields(*(set(kwargs) - create_fields)):
            return self.create(**kwargs)

    def _trusted_create_fields(
        self, kwargs: Dict[str, Any], create_schema: type
    ) -> Dict[str, Any]:
        """The fields beyond ``create_schema`` that :meth:`trusted_fields`
        lets this create set, each validated against the full model. Any
        other model field given is dropped, as the schema drops it, but
        logged: a manager that sets one without ``trusted_fields`` would
        otherwise lose it silently (and fail later, a NOT NULL column at
        insert)."""
        extra = set(kwargs) - set(create_schema.model_fields)  # type: ignore[attr-defined]
        if not extra:
            return {}
        trusted = _TRUSTED_CREATE.get()
        allowed = (
            trusted[1] if trusted is not None and trusted[0] is self else frozenset()
        )
        named = {name: kwargs[name] for name in extra if name in allowed}
        full_fields = self.model_registry.apply(self.Model).model_fields
        dropped = sorted(name for name in extra - set(named) if name in full_fields)
        if dropped:
            logger.warning(
                "%s.create dropped %s: not on its Create schema (set them inside "
                "trusted_fields, or use create_trusted)",
                type(self).__name__,
                ", ".join(dropped),
            )
        unknown = sorted(set(named) - set(full_fields))
        if unknown:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Validation error",
                    "details": [
                        {"loc": [name], "msg": "Not a field of the model"}
                        for name in unknown
                    ],
                },
            )
        validated: Dict[str, Any] = {}
        errors: List[Any] = []
        for name, value in named.items():
            try:
                validated[name] = TypeAdapter(
                    full_fields[name].annotation
                ).validate_python(value)
            except ValidationError as e:
                errors.extend({**err, "loc": [name, *err["loc"]]} for err in e.errors())
        if errors:
            raise HTTPException(
                status_code=422,
                detail={"message": "Validation error", "details": errors},
            )
        return validated

    def update_trusted(self, id: str, **kwargs) -> ModelT:
        """Update fields a client may not change, for server-side operations only.

        ``update`` validates through the model's ``Update`` schema, the
        client's view, and drops every field it doesn't declare. A
        server-side operation sometimes has to change one of those (an
        extension rewriting a record it owns, e.g. swapping two chat
        messages' speakers). This validates the changed fields against the
        full model instead, and otherwise is ``update``: it runs through the
        hook-wrapped ``update`` itself, so every before and after hook
        registered on ``update`` runs, with the same version check and cache
        invalidation. (A hook registered on every method of a class sees
        ``update_trusted`` and then ``update``.)

        Never call it with a client's payload, and never expose it through a
        route: RouterMixin's routes call ``update``, never this.
        Server-managed fields (audit, identity) are still stripped, and
        caller-owned fields still checked.
        """
        token = _TRUSTED_UPDATE.set((self, id, frozenset(kwargs)))
        try:
            return self.update(id, **kwargs)
        finally:
            _TRUSTED_UPDATE.reset(token)

    def _validated_against_model(
        self, entity_before: Any, changes: Dict[str, Any]
    ) -> Dict[str, Any]:
        """``changes`` checked against the full model (with the record's other fields as they are): a
        name that is no field of it, or a value it refuses, is a 422."""
        full_model = self.model_registry.apply(self.Model)
        unknown = sorted(set(changes) - set(full_model.model_fields))
        if unknown:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Validation error",
                    "details": [
                        {"loc": [name], "msg": "Not a field of the model"}
                        for name in unknown
                    ],
                },
            )
        current = (
            entity_before.model_dump()
            if hasattr(entity_before, "model_dump")
            else obj_to_dict(entity_before)
        )
        try:
            validated = full_model.model_validate({**current, **changes})
        except ValidationError as e:
            raise HTTPException(
                status_code=422,
                detail={"message": "Validation error", "details": e.errors()},
            )
        return {name: getattr(validated, name) for name in changes}

    def _write_update(
        self, id: str, update_args: Dict[str, Any], entity_before: Any
    ) -> ModelT:
        """The write ``update`` and ``update_trusted`` share: the version-checked database update, then the cache."""
        updated_entity = self.DB.update(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type="dto",
            override_dto=self.model_registry.apply(self.Model),
            new_properties=update_args,
            id=id,
        )
        self._forget_remembered_requester(id)

        cache = _entity_cache
        if cache is not None and self._caches_entities:
            try:
                table = self.DB.__tablename__
                old_index_vals = {
                    f: getattr(entity_before, f, None) for f in self._cache_index_fields
                }
                _cache_sync_run(
                    cache.invalidate(
                        table,
                        id,
                        {k: v for k, v in old_index_vals.items() if v} or None,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - the cache is best effort
                logger.debug("Entity cache invalidate failed for %s: %s", id, exc)
            self._cache_entity(updated_entity, id)

        return cast(ModelT, updated_entity)

    def batch_update(self, items: List[Dict[str, Any]]) -> List[Any]:
        """Update multiple entities in a batch.

        Returns successfully updated entities. On partial failure,
        collects per-item errors and raises HTTPException with both
        successful and failed details so the endpoint layer can
        return 207 Multi-Status.
        """
        results = []
        errors = []

        self._refuse_stale_batch([item["id"] for item in items if item.get("id")])
        for item in items:
            entity_id = item.get("id", "unknown")
            try:
                if not item.get("id"):
                    raise ValueError("Missing required 'id' field in batch update item")
                update_data = item.get("data", {})
                updated_entity = self.update(id=item["id"], **update_data)
                results.append(updated_entity)
            except Exception as e:
                errors.append({"id": entity_id, "error": str(e)})

        if errors:
            raise HTTPException(
                status_code=207,
                detail={
                    "message": "Partial success",
                    "successful_items": len(results),
                    "errors": errors,
                    "successful_updates": len(results),
                    "failed_updates": len(errors),
                },
            )

        return results

    def delete(self, id: str) -> None:
        """Delete an entity by ID (held, like ``update``, to the request's
        If-Match)."""
        cache = _entity_cache
        if cache is not None and self._caches_entities:
            try:
                old = self.get(id=id)
                old_index_vals = {
                    f: getattr(old, f, None) for f in self._cache_index_fields
                }
                _cache_sync_run(
                    cache.invalidate(
                        self.DB.__tablename__,
                        id,
                        {k: v for k, v in old_index_vals.items() if v} or None,
                    )
                )
            except Exception:
                try:
                    _cache_sync_run(cache.invalidate(self.DB.__tablename__, id))
                except Exception as error:
                    # The deleted row stays cached until its TTL: say so.
                    logger.warning(
                        "Could not evict deleted %s %s from the entity cache: %s",
                        self.DB.__tablename__,
                        id,
                        error,
                    )

        self.DB.delete(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            id=id,
        )
        self._forget_remembered_requester(id)

    def _forget_remembered_requester(self, id: str) -> None:
        """A user just written or deleted is read afresh: by this request's
        next manager (RequestAuth), and by every later manager and token
        check (the entity cache's requester entry). Other tables' ids are
        never requester ids, so forgetting them is a no-op."""
        from zephyrex.logic.RequestAuth import forget_requester

        forget_requester(id)
        if self._writes_users():
            evict_cached_requester(id)

    def _writes_users(self) -> bool:
        from zephyrex.logic.BLL_Auth import UserModel

        try:
            users = UserModel.DB(self.model_registry.DB.manager.Base)
        except Exception:  # noqa: BLE001 - a minimal registry has no users table
            return False
        return bool(getattr(self.DB, "__tablename__", None) == users.__tablename__)

    def batch_delete(self, ids: List[str]) -> None:
        """Delete multiple entities in a batch.

        On partial failure, raises HTTPException 207 with per-item
        results so the endpoint layer preserves successful deletes.
        """
        errors: List[Dict[str, Any]] = []
        successful = 0

        self._refuse_stale_batch(ids)
        for entity_id in ids:
            try:
                self.delete(id=entity_id)
                successful += 1
            except Exception as e:
                errors.append({"id": entity_id, "error": str(e)})

        if errors:
            raise HTTPException(
                status_code=207,
                detail={
                    "message": "Partial success",
                    "errors": errors,
                    "successful_deletes": successful,
                    "failed_deletes": len(errors),
                },
            )

    # checks if parent exists by reference_id
    def parent_validation(self, args):
        """Override this method to add validation logic for parent entities."""
        if self._parent:
            ref_model = self._parent.Model.Reference
            if ref_model:
                parent_class = ref_model.__bases__[0]
                for key in parent_class.__annotations__.keys():
                    if args.get(key) is not None:
                        self._parent.get(id=args[key])

# SPDX-License-Identifier: AGPL-3.0-or-later
import contextlib
import contextvars
import functools
import uuid
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import (
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Literal,
    Optional,
    Sequence,
    Tuple,
    Type,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)

from fastapi import HTTPException
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    String,
    event,
    func,
    inspect,
    or_,
    select,
    update,
)
from sqlalchemy.orm import (
    ORMExecuteState,
    Query,
    Session,
    aliased,
    declared_attr,
    relationship,
    with_loader_criteria,
)
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.exc import MultipleResultsFound, NoResultFound
from sqlalchemy.sql.elements import ColumnClause
from sqlalchemy.sql.selectable import FromClause, ScalarSelect, SelectBase

from zephyrex.database.DatabaseManager import DatabaseManager
from zephyrex.database.IdentifierNames import fit_identifier
from zephyrex.database.StaticPermissions import (
    ROLES_TABLE,
    PermissionType,
    check_permission,
    gen_not_found_msg,
    generate_permission_filter,
    user_has_permission,
    validate_columns,
)
from zephyrex.lib.QueryBudget import record_read
from zephyrex.lib.Environment import env
from zephyrex.lib.Preconditions import (
    PreconditionError,
    StaleVersionError,
    claim_expected_version,
    expected_version,
)
from zephyrex.lib.TypeUnions import is_optional, non_none_args
from zephyrex.lib.Logging import logger
from zephyrex.pydantic2.registry import obj_to_dict
from zephyrex.lib.ValidationErrors import field_error


def with_session(func):
    """
    Decorator to handle session creation, commit, rollback, and closing.
    Uses ModelRegistry.DB for database access.
    """

    @functools.wraps(func)
    def wrapper(
        cls,
        requester_id: String,
        model_registry,
        *args,
        **kwargs,
    ):
        if model_registry is None:
            raise ValueError("model_registry parameter is required")

        # Get session from ModelRegistry.DB
        session = model_registry.DB.session()
        db_manager = model_registry.DB.manager

        try:
            # Inject db and db_manager into the method implementation
            # This allows the method body to use 'db' and 'db_manager' variables
            # while keeping the public API clean with only model_registry
            hooks = _db_hooks(
                cls, func.__name__, requester_id, model_registry, args, kwargs
            )
            if hooks is not None:
                hooks.before()
                args, kwargs = tuple(hooks.context.args), dict(hooks.context.kwargs)
            kwargs["db"] = session
            kwargs["db_manager"] = db_manager

            result = func(cls, requester_id, model_registry, *args, **kwargs)
        except (StaleVersionError, PreconditionError, HTTPException):
            # A client's stale or missing If-Match, a refusal or a miss
            # (403, 404, 410): an expected outcome, not an error.
            session.rollback()
            raise
        except Exception as e:
            logger.error("%s.%s failed: %s", cls.__name__, func.__name__, e)
            session.rollback()
            raise
        finally:
            session.close()
        if hooks is not None:
            hooks.after(result)
        return result

    return wrapper


def _db_hooks(cls, operation: str, *call: Any) -> Any:
    """The ``hook_db`` hooks on this call, or None: they are kept by the
    manager of the table's model (``dto``)."""
    manager = getattr(getattr(cls, "dto", None), "Manager", None)
    registry = getattr(manager, "_hook_registry", None)
    # ``touch`` is bookkeeping, which runs no hooks.
    if registry is None or operation == "touch":
        return None
    from zephyrex.logic.AbstractLogicManager.layer_hooks import DBHooks

    return DBHooks.of(registry, cls, operation, *call)


def get_dto_class(cls, override_dto=None):
    """
    Determine which DTO class to use based on provided override or class default.
    """
    if override_dto:
        return override_dto
    elif hasattr(cls, "dto") and cls.dto is not None:
        return cls.dto
    return None


T = TypeVar("T")
DtoT = TypeVar("DtoT")
ModelT = TypeVar("ModelT")


def utc_now() -> datetime:
    """The current time in UTC, to the microsecond, without a zone (as the
    timestamp columns hold it). Stamped by the application: the database's
    ``now()`` keeps whole seconds on SQLite and the transaction's start on
    PostgreSQL, so two edits close together would share an ``updated_at``,
    the value a client's If-Match names."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _comparable(value: Any) -> Any:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def changed_fields(record: Any, fields: Dict[str, Any]) -> Dict[str, Any]:
    """The entries of ``fields`` that differ from ``record`` (a row, DTO or
    dict). A sign-in that re-asserts what is stored is not an edit: writing
    only what changed keeps the record's version, which every write moves.
    Timestamps compare in UTC whatever their zone."""

    def stored(name: str) -> Any:
        if isinstance(record, dict):
            return record.get(name)
        return getattr(record, name, None)

    return {
        name: value
        for name, value in fields.items()
        if _comparable(stored(name)) != _comparable(value)
    }


def validate_fields(cls, fields):
    """
    Validate that the fields exist on the model class.

    Args:
        cls: The model class
        fields: List of field names to validate

    Raises:
        HTTPException: If any field is invalid
    """
    if not fields:
        return

    # Get all column names from the model
    mapper = inspect(cls)
    valid_columns = set(column.key for column in mapper.columns)

    # Check for invalid fields
    invalid_fields = [field for field in fields if field not in valid_columns]
    if invalid_fields:
        raise field_error(
            ("query", "fields"),
            f"Invalid field(s) requested: {', '.join(invalid_fields)}",
        )


def build_query(
    session,
    cls,
    joins=[],
    options=[],
    filters=[],
    order_by=None,
    limit=None,
    offset=None,
    **kwargs,
):
    to_return = session.query(cls)

    if len(joins) > 0:
        for join in joins:
            to_return = to_return.join(join)
    if len(filters) > 0:
        for filter_condition in filters:
            to_return = to_return.filter(filter_condition)
    to_return = to_return.filter_by(**kwargs)
    if len(options) > 0:
        for option in options:
            to_return = to_return.options(option)
    if order_by:
        to_return = to_return.order_by(*order_by)
    if limit:
        to_return = to_return.limit(limit)
    if offset:
        to_return = to_return.offset(offset)
    return to_return


# ---------------------------------------------------------------------------
# CRUD guard helpers — extracted from count/exists/get/list/update/delete
# ---------------------------------------------------------------------------


# Every read sees only live rows, ROOT's included: tombstones only when asked
# for, in an ``audit_reads()`` block or with ``include_deleted=True``. ROOT's
# reads used to be audit reads by default, so every trusted read as ROOT had
# to filter ``deleted_at IS NULL`` by hand (zephyrex-vtt carried 26 such
# filters; one missed drew deleted tokens, and a deleted provider instance
# kept serving a ROOT-owned agent).
_audit_reads: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "zephyrex_audit_reads", default=False
)


@contextmanager
def audit_reads() -> Iterator[None]:
    """Within the block, ROOT's reads include soft-deleted rows (an admin's
    audit, a restore). Anyone else's reads are unchanged: their tombstones
    stay out unless a ``list`` asks with ``include_deleted=True``."""
    token = _audit_reads.set(True)
    try:
        yield
    finally:
        _audit_reads.reset(token)


_deleted_on_behalf_of: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "deleted_on_behalf_of", default=None
)


@contextmanager
def deleted_on_behalf_of(user_id: str) -> Iterator[None]:
    """Within the block, a delete ROOT or SYSTEM runs is stamped with
    ``user_id`` as ``deleted_by_user_id``: the server removes a row with its
    own authority, after the caller's own check has allowed the requester
    (a grantee leaving, a SHARE holder revoking a grant it did not make),
    and the record still names who did it. Anyone else's deletes are
    stamped with themselves, so the block cannot misattribute their own."""
    token = _deleted_on_behalf_of.set(user_id)
    try:
        yield
    finally:
        _deleted_on_behalf_of.reset(token)


def _deleted_by(requester_id: str) -> str:
    """Who a delete by ``requester_id`` is recorded as (see
    ``deleted_on_behalf_of``)."""
    from zephyrex.database.StaticPermissions import is_server_id

    acting_for = _deleted_on_behalf_of.get()
    if acting_for and is_server_id(requester_id):
        return acting_for
    return requester_id


@contextmanager
def live_reads() -> Iterator[None]:
    """Kept for callers written when ROOT's reads included tombstones: every
    read is live now, so the block changes nothing (inside an
    ``audit_reads()`` block it restores live reads)."""
    token = _audit_reads.set(False)
    try:
        yield
    finally:
        _audit_reads.reset(token)


def _root_audit_read(requester_id: str) -> bool:
    """Whether this read surfaces tombstones: ROOT's, inside ``audit_reads``."""
    from zephyrex.database.StaticPermissions import is_root_id

    return _audit_reads.get() and is_root_id(requester_id)


def _apply_soft_delete_filter(
    db_cls, requester_id: str, filters: list, include_deleted: bool = False
) -> list:
    """*filters* and, when applicable, a ``deleted_at IS NULL`` clause, as a
    new list: the caller's list is never extended (one reused for a ``list``
    and then a ``count`` would carry the first call's clauses into the
    second), and neither is the shared ``filters=[]`` default."""
    if hasattr(db_cls, "deleted_at") and not (
        include_deleted or _root_audit_read(requester_id)
    ):
        return [*filters, db_cls.deleted_at == None]
    return filters


def _should_include_deleted(
    db_cls, requester_id: str, include_deleted: bool = False
) -> bool:
    """Whether the query should set ``include_deleted=True`` (lifting the
    session-wide soft-delete filter): the caller asked, or ROOT inside
    ``audit_reads``."""
    return hasattr(db_cls, "deleted_at") and (
        include_deleted or _root_audit_read(requester_id)
    )


def _require_system_user(cls, requester_id: str, action_verb: str) -> None:
    """Raise 403 if ``cls`` is written by the server alone and the requester
    is not root/system: a system table (``system``, which also hides it from
    users) or a server-written one (``server_written``: the server's to
    write, its rows read as any model's). Every create, update and delete,
    batch included, passes here."""
    from zephyrex.database.StaticPermissions import is_server_id

    if getattr(cls, "system", False) or getattr(cls, "server_written", False):
        if not is_server_id(requester_id):
            raise HTTPException(
                status_code=403,
                detail=f"Only system users can {action_verb} {cls.__name__} records",
            )


def _check_creator_ownership(entity, requester_id: str) -> None:
    """Raise 403 if the entity was created by ROOT/SYSTEM and requester lacks privileges."""
    from zephyrex.database.StaticPermissions import is_root_id, is_server_id

    if not hasattr(entity, "created_by_user_id"):
        return

    if entity.created_by_user_id == env("ROOT_ID") and not is_root_id(requester_id):
        raise HTTPException(
            status_code=403,
            detail="Only ROOT can modify records created by ROOT",
        )

    if entity.created_by_user_id == env("SYSTEM_ID") and not is_server_id(requester_id):
        raise HTTPException(
            status_code=403,
            detail="Only system users can modify records created by SYSTEM",
        )


def _locked_for(query: Query, db_cls, target_id: Any) -> Query:
    """A write the request holds to a version (If-Match, bound through
    ``zephyrex.lib.Preconditions``) locks its row (``SELECT ... FOR UPDATE``
    where the database has row locks), so no other write lands between the
    version check and the commit. SQLite has no row locks; its single writer
    refuses a write whose read snapshot went stale instead."""
    if target_id is None:
        return query
    _, if_match = expected_version(db_cls.__tablename__, str(target_id))
    if if_match is None:
        return query
    return query.with_for_update(of=db_cls)


def _check_version(entity) -> None:
    """Hold the write to the version the request's If-Match names for this
    row: ``StaleVersionError`` when the locked row has moved on, 428 when
    If-Match is required and the request sent none. Every write path
    (generic routes, custom routes, managers, direct database writes) meets
    this check; a row no request named is not affected."""
    table = type(entity).__tablename__
    if_match = claim_expected_version(table, str(entity.id))
    if if_match is not None and not if_match.matches(entity):
        raise StaleVersionError(table, str(entity.id))


def _write_target(
    cls,
    db: Session,
    db_manager,
    requester_id: str,
    permission,
    filters,
    check_permissions: bool,
    criteria: Dict[str, Any],
    allow_nonexistent: bool,
    purpose: str,
    action_verb: str,
    multiple: HTTPException,
) -> Any:
    """The one row ``update`` or ``delete`` writes: found by ``criteria`` and
    ``filters`` under the requester's ``permission`` filter, locked when the
    request holds it to a version, then held to the server-only, creator and
    version checks. ``None`` when it is missing and ``allow_nonexistent``;
    otherwise a missing row is 404 and several are ``multiple``."""
    additional_filters = []
    if check_permissions:
        from zephyrex.database.StaticPermissions import generate_permission_filter

        additional_filters.append(
            generate_permission_filter(
                requester_id,
                cls,
                db,
                db_manager.Base,
                permission,
                db_manager=db_manager,
            )
        )
    query = _locked_for(
        build_query(db, cls, filters=filters + additional_filters, **criteria),
        cls,
        criteria.get("id"),
    )
    try:
        entity = query.one()
    except NoResultFound:
        if allow_nonexistent:
            logger.debug(f"{cls.__name__} not found for {purpose}. Skipping.")
            return None
        raise HTTPException(status_code=404, detail=f"{cls.__name__} not found")
    except MultipleResultsFound:
        raise multiple
    _require_system_user(cls, requester_id, action_verb)
    _check_creator_ownership(entity, requester_id)
    _check_version(entity)
    return entity


def _delete_each(cls, db: Session, requester_id: str, conditions, hooks) -> int:
    """``delete_where``'s per-row path: ``delete``'s checks and hooks for each
    row the conditions match, one commit for all."""
    rows = db.query(cls).filter(*conditions).order_by(cls.id).all()
    now = datetime.now(timezone.utc)
    for row in rows:
        _check_creator_ownership(row, requester_id)
        _check_version(row)
        for hook in hooks.get("before") or ():
            hook(row, db)
        if hasattr(cls, "deleted_at"):
            row.deleted_at = now
        if hasattr(cls, "deleted_by_user_id"):
            row.deleted_by_user_id = _deleted_by(requester_id)
    db.commit()
    for row in rows:
        for hook in hooks.get("after") or ():
            hook(row, db)
    return len(rows)


def _partition_window(
    db: Session,
    db_cls: Any,
    joins: Sequence[Any],
    filters: Sequence[Any],
    kwargs: Dict[str, Any],
    column: Any,
    limit: int,
    offset: int,
) -> Any:
    """``id IN`` the rows numbered ``offset + 1`` to ``offset + limit``
    within each value of ``column``, in id order, numbered over the rows
    every other condition of the read admits (soft delete, VIEW, the
    caller's): a row the read would not return takes no slot."""
    numbered = (
        build_query(db, db_cls, joins, [], filters, **kwargs)
        .with_entities(
            db_cls.id.label("id"),
            func.row_number().over(partition_by=column, order_by=db_cls.id).label("rn"),
        )
        .subquery()
    )
    first = int(offset or 0)
    return db_cls.id.in_(
        select(numbered.c.id).where(
            numbered.c.rn > first, numbered.c.rn <= first + int(limit)
        )
    )


# A relationship path an ``include`` loads: relationship keys from the queried
# model down (``("user_teams", "team")``).
IncludePath = Tuple[str, ...]

# Parent ids per related-row query, so a long result never binds more
# parameters than a database allows in one statement.
_INCLUDE_BATCH_SIZE = 500


def _visible_related(
    db: Session,
    db_manager: Any,
    requester_id: str,
    relation: Any,
    parent_ids: List[Any],
) -> Dict[Any, List[Any]]:
    """The rows ``relation`` reaches from each of ``parent_ids`` that the
    requester may view, by parent id: the related model is queried directly,
    under the VIEW filter and soft-delete rule a read of it applies, and
    joined back to an alias of the parent only to learn which parent each
    row belongs to."""
    target = relation.mapper.class_
    parent = aliased(relation.parent.class_)
    visibility = _apply_soft_delete_filter(target, requester_id, [])
    visibility.append(
        generate_permission_filter(
            requester_id,
            target,
            db,
            db_manager.Base,
            PermissionType.VIEW,
            db_manager=db_manager,
        )
    )
    related: Dict[Any, List[Any]] = {}
    # (parent id, row identity) pairs already listed: a row the join reaches
    # twice is listed once.
    seen: set[Tuple[Any, int]] = set()
    for start in range(0, len(parent_ids), _INCLUDE_BATCH_SIZE):
        query = (
            db.query(parent.id, target)
            .join(getattr(parent, relation.key))
            .filter(parent.id.in_(parent_ids[start : start + _INCLUDE_BATCH_SIZE]))
            .filter(*visibility)
        )
        if relation.order_by:
            query = query.order_by(*relation.order_by)
        if _should_include_deleted(target, requester_id):
            query = query.execution_options(include_deleted=True)
        for parent_id, row in query.all():
            rows = related.setdefault(parent_id, [])
            if (parent_id, id(row)) not in seen:
                seen.add((parent_id, id(row)))
                rows.append(row)
    return related


def load_visible_includes(
    db: Session,
    db_manager: Any,
    requester_id: str,
    rows: List[Any],
    include: Sequence[IncludePath],
) -> None:
    """Load each relationship path in ``include`` onto ``rows`` (ORM rows of
    one model, from ``db``), keeping only the related rows the requester
    could read directly: a reference they may not see is ``None`` and a
    collection holds only its visible members. One query per relationship
    and level, whatever the number of rows."""
    if not rows or not include:
        return
    tails_by_key: Dict[str, List[IncludePath]] = {}
    for path in include:
        if path:
            tails_by_key.setdefault(path[0], []).append(path[1:])
    relationships = inspect(type(rows[0])).relationships
    parent_ids = [row.id for row in rows]
    for key, tails in tails_by_key.items():
        relation = relationships.get(key)
        if relation is None:
            continue
        related = _visible_related(db, db_manager, requester_id, relation, parent_ids)
        reached: Dict[int, Any] = {}
        for row in rows:
            found = related.get(row.id, [])
            set_committed_value(
                row,
                key,
                found if relation.uselist else (found[0] if found else None),
            )
            reached.update((id(item), item) for item in found)
        load_visible_includes(
            db,
            db_manager,
            requester_id,
            list(reached.values()),
            [tail for tail in tails if tail],
        )


def _filter_dict_fields(entity_dict: dict, fields: List[str]) -> None:
    """Remove keys from *entity_dict* that are not in *fields*.

    Loaded SQLAlchemy relationships (dicts with an ``id`` key or lists of
    such dicts) are always preserved so that ``fields`` and ``include``
    parameters can be combined.  Mutates *entity_dict* in place.
    """
    keys_to_remove = []
    for key in list(entity_dict.keys()):
        if key not in fields:
            value = entity_dict[key]
            is_relationship = False
            if isinstance(value, dict) and "id" in value:
                is_relationship = True
            elif (
                isinstance(value, list)
                and value
                and isinstance(value[0], dict)
                and "id" in value[0]
            ):
                is_relationship = True

            if not is_relationship:
                keys_to_remove.append(key)

    for key in keys_to_remove:
        del entity_dict[key]


class Reader:
    """Who a conversion for output is for: the requester and the registry,
    plus a memo a row redactor may keep its per-read answers in."""

    def __init__(self, requester_id: str, model_registry: Any) -> None:
        self.requester_id = str(requester_id)
        self.model_registry = model_registry
        self.memo: Dict[Any, Any] = {}


_reader: contextvars.ContextVar[Optional[Reader]] = contextvars.ContextVar(
    "zephyrex_reader", default=None
)


def current_reader() -> Optional[Reader]:
    """The reader of the conversion in progress (see ``register_row_redactor``),
    or None outside one."""
    return _reader.get()


@contextlib.contextmanager
def reading_as(requester_id: str, model_registry: Any) -> Iterator[Reader]:
    """Convert rows for ``requester_id`` inside the block: row redactors
    decide each row's fields for them. The reader is reset on leaving, after
    a failure too."""
    token = _reader.set(Reader(requester_id, model_registry))
    try:
        yield _reader.get()  # type: ignore[misc]
    finally:
        _reader.reset(token)


def db_to_return_type(
    entity: Union[T, List[T]],
    return_type: Literal["db", "dict", "dto", "model"] = "dict",
    dto_type: Optional[Type[DtoT]] | None = None,
    fields: List[str] = [],
    reader: Optional[Tuple[str, Any]] = None,
) -> Union[T, DtoT, ModelT, List[Union[T, DtoT, ModelT]]]:
    """:func:`_db_to_return_type` for ``reader`` (``(requester_id,
    model_registry)``): row redactors decide each row's fields for them."""
    # The same rows go through: typed loosely so the inner TypeVars bind.
    rows: Any = entity
    if reader is None:
        return _db_to_return_type(rows, return_type, dto_type, fields)
    with reading_as(*reader):
        return _db_to_return_type(rows, return_type, dto_type, fields)


def _db_to_return_type(
    entity: Union[T, List[T]],
    return_type: Literal["db", "dict", "dto", "model"] = "dict",
    dto_type: Optional[Type[DtoT]] | None = None,
    fields: List[str] = [],
) -> Union[T, DtoT, ModelT, List[Union[T, DtoT, ModelT]]]:
    """
    Convert database entity to specified return type, handling nested objects and relationships.
    When return_type is "dict" and fields is provided, only the specified fields will be included.

    Args:
        entity: The database entity or list of entities to convert
        return_type: The desired return type format
        dto_type: The DTO type class to convert to
        fields: List of fields to include in the response (only for return_type="dict")

    Returns:
        The converted entity in the requested format
    """
    if entity is None:
        return None  # type: ignore[return-value]

    if return_type == "db":
        return entity  # type: ignore[return-value]

    elif return_type == "dict":
        # Convert to dictionary
        if isinstance(entity, list):
            if not entity:
                return []

            dict_entities = [obj_to_dict(item) for item in entity]
            if fields:
                for entity_dict in dict_entities:
                    _filter_dict_fields(entity_dict, fields)

            return dict_entities
        else:
            # First convert the entire entity to dict to avoid expired attribute issues
            entity_dict = obj_to_dict(entity)
            if fields:
                _filter_dict_fields(entity_dict, fields)

            return entity_dict  # type: ignore[no-any-return]

    elif return_type in ["dto", "model"] and dto_type:
        if fields:
            # Fields parameter is only valid for dict return type
            raise HTTPException(
                status_code=400,
                detail="Fields parameter can only be used with return_type='dict'",
            )

        # Convert to DTO or Model
        if isinstance(entity, list):
            dto_instances = []
            for item in entity:
                # Convert each entity to dict first
                item_dict = obj_to_dict(item)
                # Process nested objects in the dict
                item_dict = _process_nested_objects(item_dict, dto_type)
                # Create DTO instance
                dto_instance = dto_type(**item_dict)
                dto_instances.append(dto_instance)

            return dto_instances  # type: ignore[return-value]
        else:
            # Convert entity to dict
            entity_dict = obj_to_dict(entity)
            # Process nested objects in the dict
            entity_dict = _process_nested_objects(entity_dict, dto_type)
            # Create DTO instance
            dto_instance = dto_type(**entity_dict)

            return dto_instance

    # Default return the original entity
    return entity  # type: ignore[return-value]


# Resolved type hints are deterministic per class, so memoize them keyed on the
# class object itself. ``db_to_return_type`` resolves the same DTO/model class
# once per row (and again per nested field); keying on the class collapses that
# O(rows x nesting) recomputation to one resolution per class.
_type_hints_cache: dict[type, dict[str, Any]] = {}


def _cached_type_hints(cls):
    """Return ``get_type_hints(cls)``, memoized on the class object.

    Callers must treat the returned mapping as read-only — it is shared across
    calls and never copied.
    """
    hints = _type_hints_cache.get(cls)
    if hints is None:
        hints = get_type_hints(cls)
        _type_hints_cache[cls] = hints
    return hints


def _process_nested_objects(data_dict, parent_dto_type):
    """
    Process nested objects in a dictionary based on parent DTO type annotations.
    Handles recursive conversion of nested objects and lists.
    """
    result = {}

    # Get type hints from the DTO class and all its parent classes (memoized).
    type_hints = _cached_type_hints(parent_dto_type)
    kinds = _field_kinds(parent_dto_type, type_hints)

    for key, value in data_dict.items():
        kind = kinds.get(key)
        # No hint, None, or a hint the conversion hands back unchanged.
        if (
            kind is None
            or value is None
            or kind == "same"
            or (kind == "model" and type(value) in _PLAIN_VALUES)
        ):
            result[key] = value
            continue
        result[key] = _convert_based_on_type_hint(value, type_hints[key])

    return result


# The value types ``_convert_based_on_type_hint`` returns unchanged under a
# model hint: not a dict and without ``__dict__``.
_PLAIN_VALUES = frozenset({str, int, float, bool})

_field_kinds_cache: dict[type, dict[str, str]] = {}


def _field_kinds(cls: type, type_hints: dict[str, Any]) -> dict[str, str]:
    """Each hinted field's kind once Optional is unwrapped, per class:
    ``same`` where ``_convert_based_on_type_hint`` returns every value as it
    is (Any, str/int/float/bool, an Optional with nothing in it), else the
    kind (``model`` returns plain values unchanged too). Lets a row's
    conversion skip the call for most of its columns."""
    kinds = _field_kinds_cache.get(cls)
    if kinds is None:
        kinds = {}
        for name, hint in type_hints.items():
            kind, arg = _hint_shape(hint)
            while kind == "optional" and arg is not None:
                kind, arg = _hint_shape(arg)
            kinds[name] = "same" if kind in ("any", "primitive", "optional") else kind
        _field_kinds_cache[cls] = kinds
    return kinds


def _hint_shape_uncached(type_hint: Any) -> Tuple[str, Any]:
    if type_hint is Any:
        return ("any", None)
    if is_optional(type_hint):
        members = non_none_args(type_hint)
        return ("optional", members[0] if members else None)
    origin = get_origin(type_hint)
    if origin is list:
        args = get_args(type_hint)
        return ("list", args[0] if args else Any)
    if origin is dict:
        return ("dict", None)
    if hasattr(type_hint, "__mro__") and "Enum" in [
        c.__name__ for c in type_hint.__mro__
    ]:
        return ("enum", None)
    if type_hint in (str, int, float, bool):
        return ("primitive", None)
    return ("model", None)


_hint_shapes: dict[Any, Tuple[str, Any]] = {}


def _hint_shape(type_hint: Any) -> Tuple[str, Any]:
    """What kind of hint ``type_hint`` is, worked out once per hint: the
    conversion runs per value of every row (tens of thousands of times per
    request), and re-deriving Optional/list/enum each time was most of its
    cost (rpg-ai turn-context profile, 2026-12-04)."""
    try:
        shape = _hint_shapes.get(type_hint)
    except TypeError:  # an unhashable hint
        return _hint_shape_uncached(type_hint)
    if shape is None:
        shape = _hint_shape_uncached(type_hint)
        _hint_shapes[type_hint] = shape
    return shape


def _convert_based_on_type_hint(value, type_hint):
    """
    Convert a value based on its type hint.
    Handles primitive types, lists, optionals, nested objects, and enums.
    """
    if value is None:
        return None

    kind, arg = _hint_shape(type_hint)
    # typing.Any cannot be instantiated: the value stays as it is.
    if kind == "any":
        return value
    if kind == "optional":
        return _convert_based_on_type_hint(value, arg) if arg is not None else value
    if kind == "list":
        if not isinstance(value, list):
            return []
        return [_convert_based_on_type_hint(item, arg) for item in value]
    if kind == "dict":
        return value if isinstance(value, dict) else {}
    if kind == "primitive":
        return value

    if kind == "enum":
        # For enum types, handle differently
        if isinstance(value, type_hint):
            return value

        # If the value is already a valid enum value (like an int or string)
        try:
            # Try direct conversion first
            return type_hint(value)
        except (ValueError, TypeError):
            pass

        # Try to find by name if it's a string
        if isinstance(value, str):
            try:
                return getattr(type_hint, value)
            except (AttributeError, TypeError):
                pass

        # Return as-is if conversion fails
        return value

    # Check if the value is a SQLAlchemy object and type_hint is a BLL model
    if hasattr(value, "__dict__") and hasattr(value, "__table__"):
        # This is a SQLAlchemy object
        # Check if type_hint is a BLL model (has DB attribute)
        if hasattr(type_hint, "DB"):
            # Convert SQLAlchemy object to dictionary first
            value_dict = obj_to_dict(value)
            # Process nested objects recursively for the BLL model
            value_dict = _process_nested_objects(value_dict, type_hint)
            # Create BLL model instance
            return type_hint(**value_dict)
        else:
            # Convert to dict and process as before
            value_dict = obj_to_dict(value)
            # For model types with nested fields, process recursively
            if hasattr(type_hint, "__annotations__"):
                value_dict = _process_nested_objects(value_dict, type_hint)
            # Create an instance of the target type
            return type_hint(**value_dict)

    # Handle model types (custom classes)
    if isinstance(value, dict):
        # Already a dict, convert directly to the target type
        return type_hint(**value)

    if hasattr(value, "__dict__"):
        # Convert to dict first
        value_dict = obj_to_dict(value)

        # For model types with nested fields, process recursively
        if hasattr(type_hint, "__annotations__"):
            value_dict = _process_nested_objects(value_dict, type_hint)

        # Create an instance of the target type
        return type_hint(**value_dict)

    # Default case: return value as is
    return value


class HookDict(dict):
    """Dictionary subclass that allows attribute access to dictionary items"""

    def __getattr__(self, name):
        if name in self:
            value = self[name]
            if isinstance(value, dict):
                return HookDict(value)
            return value
        raise AttributeError(
            f"'{self.__class__.__name__}' object has no attribute '{name}'"
        )

    def __setattr__(self, name, value):
        self[name] = value


# Global hooks registry to properly handle inheritance. Weak keys: each app
# boot makes its own model classes, and a strong dict kept every disposed
# app's classes (and through them the app) for the life of the process.
_hooks_registry: "weakref.WeakKeyDictionary[type, HookDict]" = (
    weakref.WeakKeyDictionary()
)
hook_types = ["create", "update", "delete", "get", "list"]


def get_hooks_for_class(cls):
    """Get or create hooks for a class"""
    if cls not in _hooks_registry:
        # Create a new hooks dictionary for this class with all required hook types
        _hooks_registry[cls] = HookDict(
            {
                hook_type: HookDict({"before": [], "after": []})
                for hook_type in hook_types
            }
        )

    # Ensure all required hook types exist
    hooks = _hooks_registry[cls]

    for hook_type in hook_types:
        if hook_type not in hooks:
            hooks[hook_type] = HookDict({"before": [], "after": []})

    return _hooks_registry[cls]


# Descriptor for class-level hooks
class HooksDescriptor:
    def __get__(self, obj, objtype=None):
        if objtype is None:
            objtype = type(obj)
        return get_hooks_for_class(objtype)


class BaseMixin:
    system = False
    seed_list = []  # type: ignore[var-annotated]

    @classmethod
    def DB(cls, declarative_base=None):
        raise RuntimeError(
            "Attempted to convert a model to a DB object but it was already a DB object!"
        )

    @classmethod
    def register_seed_items(cls, items):
        cls.seed_list.extend(items)

    # Class-level hooks property
    hooks = HooksDescriptor()

    @classmethod
    def create_foreign_key(cls, target_entity, model_registry=None, **kwargs):
        """
        Create a foreign key column that references the target entity's id.

        Args:
            target_entity: The target entity class to reference
            model_registry: ModelRegistry instance to get PK type from (optional)
            **kwargs: Additional column arguments

        Returns:
            SQLAlchemy Column with foreign key constraint
        """
        constraint_name = kwargs.pop("constraint_name", None)
        if not constraint_name:
            constraint_name = f"fk_{cls.__tablename__}_{target_entity.__tablename__}_id"
        else:
            constraint_name = constraint_name.format(
                source=cls.__tablename__, target=target_entity.__tablename__
            )
        constraint_name = fit_identifier(constraint_name)

        logger.debug(
            f"Creating FK for {cls.__tablename__} -> {target_entity.__tablename__}: {constraint_name}"
        )
        ondelete = kwargs.pop("ondelete", None)
        fk = ForeignKey(
            f"{target_entity.__tablename__}.id", ondelete=ondelete, name=constraint_name
        )

        # Use provided model registry or default to String type
        pk_type = model_registry.DB.manager.PK_TYPE if model_registry else String

        # Filter out non-SQLAlchemy kwargs to avoid warnings
        valid_column_kwargs = {
            k: v for k, v in kwargs.items() if k not in ["db_manager", "model_registry"]
        }
        # A reference is read by its value (list by it, get by it): indexed
        # unless the caller says otherwise.
        valid_column_kwargs.setdefault("index", True)
        return Column(pk_type, fk, **valid_column_kwargs)

    @declared_attr
    def id(cls):
        # Default to String type for ID column - individual models can override if needed
        def generate_id():
            # Always generate string UUIDs for maximum compatibility
            return str(uuid.uuid4())

        return Column(
            String,
            primary_key=True,
            default=generate_id,
        )

    @declared_attr
    def created_at(cls):
        return Column(DateTime, default=utc_now)

    @declared_attr
    def created_by_user_id(cls):
        # Use String type for user ID references for consistency
        return Column(String, nullable=True)

    @classmethod
    def user_has_read_access(
        cls,
        user_id,
        id,
        db,
        db_manager: DatabaseManager,
        minimum_role=None,
        referred=False,
    ):
        """
        Checks if a user has read access to a specific record.

        Args:
            user_id (str): The ID of the user requesting access
            id (str): The ID of the record to check
            db (Session): Database session
            db_manager (DatabaseManager, optional): Database manager instance
            minimum_role (str, optional): Minimum role required. Defaults to None.
            referred (bool, optional): Whether this check is for a referenced entity.

        Returns:
            bool: True if access is granted, False otherwise
        """
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            inherits_access,
            is_any_internal_id,
            is_root_id,
        )

        # Use the provided database session and manager
        # db parameter is already provided
        declarative_base = db_manager.Base

        # cls is already the SQLAlchemy model class
        db_cls = cls

        # Get the record
        record = db.query(db_cls).filter(db_cls.id == id).first()
        if not record:
            return False

        # Check for deleted records - only ROOT_ID can see them
        if hasattr(record, "deleted_at") and record.deleted_at is not None:
            return is_root_id(user_id)

        # Check system flag - only ROOT_ID and SYSTEM_ID can access system-flagged tables
        if hasattr(cls, "system") and getattr(cls, "system", False):
            if not is_any_internal_id(user_id):
                return False

        # Check for records created by ROOT_ID - only ROOT_ID can access them,
        # unless they inherit their access, when their parents decide, or
        # are roles, which answer to their own rule (a team's role root made
        # is still the team's).
        if (
            hasattr(record, "created_by_user_id")
            and record.created_by_user_id == env("ROOT_ID")
            and not inherits_access(db_cls)
            and getattr(db_cls, "__tablename__", None) != ROLES_TABLE
        ):
            return user_id == env("ROOT_ID")

        # For non-referred checks, use the unified permission system
        if not referred:
            result, _ = check_permission(
                user_id,
                cls,
                id,
                db,
                declarative_base,
                PermissionType.VIEW if minimum_role is None else None,
                minimum_role=minimum_role,
            )
            return result == PermissionResult.GRANTED

        return False

    @classmethod
    def user_has_admin_access(cls, user_id, id, db, db_manager: DatabaseManager):
        """Check if a user has admin (edit) access for a record."""
        return user_has_permission(
            user_id, cls, id, db, PermissionType.EDIT, db_manager=db_manager
        )

    @classmethod
    def user_has_all_access(cls, user_id, id, db, db_manager: DatabaseManager):
        """Check if a user has full (share) access for a record."""
        return user_has_permission(
            user_id, cls, id, db, PermissionType.SHARE, db_manager=db_manager
        )

    @classmethod
    def user_can_create(cls, user_id, db, team_id=None, minimum_role="user", **kwargs):
        """
        Checks if a user can create an entity of this class.

        Args:
            user_id: ID of the user
            db: Database session
            team_id: Team ID if relevant
            minimum_role: Minimum role required
            **kwargs: Additional parameters

        Returns:
            bool: True if the user can create, False otherwise
        """
        from zephyrex.database.StaticPermissions import (
            check_access_to_all_referenced_entities,
            is_root_id,
            is_server_id,
            is_system_id,
            may_name_team,
            user_can_create_referenced_entity,
        )

        # ROOT can create anything; so can SYSTEM, the framework's own
        # identity for seeding and internal automation (the permission filter
        # already lets it see every record, and the manager layer checks what
        # it changes). Without this, a seeded row whose class inherits access
        # through a reference (a rotation's instance links) is refused.
        if is_server_id(user_id):
            return True

        # Check system flag - only ROOT_ID and SYSTEM_ID can create in system-flagged tables
        if hasattr(cls, "system") and getattr(cls, "system", False):
            return False

        # A record that names a team is created by a live member of it.
        if not may_name_team(user_id, cls, team_id, db):
            return False

        # Check if user has access to all referenced entities
        can_access, missing_entity = check_access_to_all_referenced_entities(
            user_id, cls, db, minimum_role, **kwargs
        )
        if not can_access:
            return False

        # Check create permissions based on create_permission_reference
        can_create, _ = user_can_create_referenced_entity(
            cls, user_id, db, minimum_role, **kwargs
        )
        return can_create

    @classmethod
    @with_session
    def create(
        cls: Type[T],
        requester_id: str,
        model_registry,
        return_type: Literal["db", "dict", "dto", "model"] = "dict",
        fields=[],
        override_dto: Optional[Type[DtoT]] | None = None,
        **kwargs,
    ) -> T:
        """Create a new database entity."""
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            PermissionType,
            is_root_id,
            is_system_id,
        )

        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        # Validate fields parameter
        validate_fields(cls, fields)

        _require_system_user(cls, requester_id, "create")

        # Check if the user can create this entity
        # Remove user_id from kwargs if it exists to prevent duplicate parameters
        create_kwargs = kwargs.copy()
        if "user_id" in create_kwargs:
            create_kwargs.pop("user_id")

        if not cls.user_can_create(requester_id, db, **create_kwargs):  # type: ignore[attr-defined]
            raise HTTPException(
                status_code=403, detail=f"Not authorized to create {cls.__name__}"
            )

        # Generate a UUID if not provided
        data = dict(kwargs)
        if "id" not in data:
            data["id"] = str(uuid.uuid4())

        # Add created_by_user_id if the entity has this column
        if hasattr(cls, "created_by_user_id"):
            data["created_by_user_id"] = requester_id

        # Get hooks for before_create
        hooks = cls.hooks  # type: ignore[attr-defined]
        if "create" in hooks and "before" in hooks["create"]:
            before_hooks = hooks["create"]["before"]
            if before_hooks:
                hook_dict = HookDict(data)
                for hook in before_hooks:
                    hook(hook_dict, db)
                # Extract data from the hook dict
                data = {k: v for k, v in hook_dict.items()}

        # Create the entity
        entity = cls(**data)
        db.add(entity)
        db.flush()
        if cls.__tablename__ == "users":  # type: ignore[attr-defined]
            entity.created_by_user_id = entity.id  # type: ignore[attr-defined]
        db.commit()
        db.refresh(entity)

        # Get hooks for after_create
        if "create" in hooks and "after" in hooks["create"]:
            after_hooks = hooks["create"]["after"]
            if after_hooks:
                for hook in after_hooks:
                    hook(entity, db)

        # Convert to requested return type
        return db_to_return_type(entity, return_type, override_dto, fields, reader=(requester_id, model_registry))  # type: ignore[arg-type, return-value]

    @classmethod
    @with_session
    def count(
        cls: Type[T],
        requester_id: str,
        model_registry,
        joins=[],
        options=[],
        filters=[],
        check_permissions=True,
        minimum_role=None,
        include_deleted: bool = False,
        **kwargs,
    ) -> int:
        """
        Count records with permission filtering.

        Args:
            requester_id: The ID of the user making the request
            db: Database session
            joins: List of join conditions
            options: List of query options
            filters: List of filter conditions
            check_permissions: Whether to apply permission filtering
            minimum_role: Minimum role required for access
            include_deleted: Count soft-deleted rows too (still under the
                VIEW filter); ROOT's reads include them inside ``audit_reads``
            **kwargs: Additional filter criteria

        Returns:
            int: Number of matching records
        """
        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        validate_columns(cls, **kwargs)

        # Use injected database session and manager from decorator
        # db and db_manager are already available from @with_session
        declarative_base = db_manager.Base

        # Get the SQLAlchemy model
        db_cls = cls

        # Add permission filtering
        if check_permissions:
            # Import here to avoid circular imports
            from zephyrex.database.StaticPermissions import (
                PermissionType,
                generate_permission_filter,
                is_root_id,
            )

            perm_filter = generate_permission_filter(
                requester_id,
                cls,
                db,
                declarative_base,
                PermissionType.VIEW,
                minimum_role=minimum_role,
                db_manager=db_manager,
                include_deleted=include_deleted,
            )
            filters = [*filters, perm_filter]

            filters = _apply_soft_delete_filter(
                db_cls, requester_id, filters, include_deleted
            )

        # Build query with all filters
        query = build_query(db, db_cls, joins, options, filters, **kwargs)

        # Tombstones when asked for, or ROOT's inside audit_reads.
        if _should_include_deleted(
            db_cls, requester_id if check_permissions else "", include_deleted
        ):
            query = query.execution_options(include_deleted=True)

        # Get count
        return query.count()  # type: ignore[no-any-return]

    @classmethod
    @with_session
    def exists(
        cls: Type[T],
        requester_id: str,
        model_registry,
        joins=[],
        options=[],
        filters=[],
        include_deleted: bool = False,
        **kwargs,
    ) -> bool:
        """Check if at least one record matching the criteria exists and is
        accessible; soft-deleted rows count only with ``include_deleted=True``
        (or for ROOT inside ``audit_reads``)."""
        from zephyrex.database.StaticPermissions import PermissionType, is_root_id

        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        # Validate kwargs
        validate_columns(cls, **kwargs)

        # Use injected database session and manager from decorator
        # db and db_manager are already available from @with_session
        declarative_base = db_manager.Base

        # Get the SQLAlchemy model
        db_cls = cls

        # Apply proper permission filtering
        if "id" in kwargs:
            # Specific ID lookup - use direct permission check
            record_id = kwargs["id"]

            # Get the record to check if it exists
            lookup = db.query(db_cls).filter(db_cls.id == record_id)  # type: ignore[attr-defined]
            if _should_include_deleted(db_cls, requester_id, include_deleted):
                lookup = lookup.execution_options(include_deleted=True)
            record = lookup.first()
            if record is None:
                return False

            # For User model, handle special cases
            if cls.__tablename__ == "users":  # type: ignore[attr-defined]
                # Check if the user is looking up their own record
                if (
                    hasattr(record, "deleted_at")
                    and record.deleted_at is not None
                    and not _should_include_deleted(
                        db_cls, requester_id, include_deleted
                    )
                ):
                    return False

                if requester_id == record_id:
                    return True

                # Check if record was created by ROOT_ID - only ROOT_ID can access
                if (
                    hasattr(record, "created_by_user_id")
                    and record.created_by_user_id == env("ROOT_ID")
                    and not is_root_id(requester_id)
                ):
                    return False

            # Otherwise, use permission system with a special direct check for User model
            if cls.__tablename__ == "users":  # type: ignore[attr-defined]
                # Use the model's user_has_read_access method if available
                return cls.user_has_read_access(  # type: ignore[attr-defined, no-any-return]
                    requester_id, record_id, db, db_manager=db_manager
                )
            else:
                # Add permission filter
                perm_filter = generate_permission_filter(
                    requester_id,
                    cls,
                    db,
                    declarative_base,
                    PermissionType.VIEW,
                    db_manager=db_manager,
                    include_deleted=include_deleted,
                )
                filters = [*filters, perm_filter]

                filters = _apply_soft_delete_filter(
                    db_cls, requester_id, filters, include_deleted
                )

                # Build a query with the filters
                query = build_query(
                    db, db_cls, joins=joins, options=options, filters=filters, **kwargs
                )

                if _should_include_deleted(db_cls, requester_id, include_deleted):
                    query = query.execution_options(include_deleted=True)

                # Check if any results exist with permission filtering
                return query.first() is not None
        else:
            # Collection lookup - use standard permission filter
            # Add permission filter
            perm_filter = generate_permission_filter(
                requester_id,
                cls,
                db,
                declarative_base,
                PermissionType.VIEW,
                include_deleted=include_deleted,
            )
            filters = [*filters, perm_filter]

            filters = _apply_soft_delete_filter(
                db_cls, requester_id, filters, include_deleted
            )

            # Build a query with the filters
            query = build_query(
                db, db_cls, joins=joins, options=options, filters=filters, **kwargs
            )

            if _should_include_deleted(db_cls, requester_id, include_deleted):
                query = query.execution_options(include_deleted=True)

            # Check if any results exist with permission filtering
            return query.first() is not None

    @classmethod
    @with_session
    def get(
        cls: Type[T],
        requester_id: str,
        model_registry,
        return_type: Literal["db", "dict", "dto", "model"] = "dict",
        joins=[],
        options=[],
        filters=[],
        fields=[],
        allow_nonexistent=False,
        override_dto: Optional[Type[DtoT]] | None = None,
        include: Sequence[IncludePath] = (),
        include_deleted: bool = False,
        **kwargs,
    ) -> T:
        """One record the requester may view, with the relationship paths in
        ``include`` loaded under the same rule (``load_visible_includes``).

        A soft-deleted record is returned only with ``include_deleted=True``
        (or to ROOT inside ``audit_reads``); otherwise it is 404, to everyone."""
        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        validate_columns(cls, **kwargs)

        # Validate that fields exist on the model
        validate_fields(cls, fields)

        # Use injected database session and manager from decorator
        # db and db_manager are already available from @with_session
        declarative_base = db_manager.Base

        # Get the SQLAlchemy model
        db_cls = cls

        filters = _apply_soft_delete_filter(
            db_cls, requester_id, filters, include_deleted
        )

        # Apply permission filter
        perm_filter = generate_permission_filter(
            requester_id,
            cls,
            db,
            declarative_base,
            PermissionType.VIEW,
            db_manager=db_manager,
            include_deleted=include_deleted,
        )  # Default VIEW for get
        if perm_filter is not None:
            filters = [*filters, perm_filter]

        # Build query with permission filter included
        query = build_query(db, db_cls, joins, options, filters, **kwargs)

        if _should_include_deleted(db_cls, requester_id, include_deleted):
            query = query.execution_options(include_deleted=True)

        # Get the single result
        try:
            result = query.one()
            load_visible_includes(db, db_manager, requester_id, [result], include)
            to_return = db_to_return_type(
                result,
                return_type,
                get_dto_class(cls, override_dto),
                fields=fields,
                reader=(requester_id, model_registry),
            )

            return to_return  # type: ignore[return-value]
        except NoResultFound:
            # Special case for entity_id="self" and providing self_entity
            if kwargs.get("entity_id") == "self" and "self_entity" in kwargs:
                return db_to_return_type(  # type: ignore[return-value]
                    kwargs["self_entity"],
                    return_type,
                    get_dto_class(cls, override_dto),
                    fields=fields,
                    reader=(requester_id, model_registry),
                )
            if allow_nonexistent:
                return None  # type: ignore[return-value]
            if hasattr(db_cls, "deleted_at"):
                tombstone = build_query(db, db_cls, **kwargs).first()
                if (
                    tombstone is not None
                    and getattr(tombstone, "deleted_at", None) is not None
                ):
                    if (
                        hasattr(tombstone, "privacy_erased")
                        and tombstone.privacy_erased
                    ):
                        raise HTTPException(
                            status_code=451, detail="Unavailable for legal reasons"
                        )
                    raise HTTPException(status_code=410, detail="Gone")
            raise HTTPException(status_code=404, detail=gen_not_found_msg(cls.__name__))
        except MultipleResultsFound:
            raise HTTPException(
                status_code=409,
                detail=f"Request uncovered multiple {cls.__name__} when only one was expected.",
            )

    @classmethod
    @with_session
    def list(
        cls: Type[T],
        requester_id: str,
        model_registry,
        return_type: Literal["db", "dict", "dto", "model"] = "dict",
        joins=[],
        options=[],
        filters=[],
        order_by=None,
        limit=None,
        offset=None,
        fields=[],
        override_dto: Optional[Type[DtoT]] | None = None,
        check_permissions=True,
        minimum_role=None,
        include: Sequence[IncludePath] = (),
        include_deleted: bool = False,
        partition_by: Optional[Tuple[Any, int, int]] = None,
        **kwargs,
    ) -> List[T]:
        """
        List records with permission filtering.

        Args:
            requester_id: The ID of the user making the request
            db: Database session
            return_type: The return type format ("db", "dict", "dto", "model")
            joins: List of join conditions
            options: List of query options
            filters: List of filter conditions
            order_by: Order by criteria
            limit: Maximum number of records to return
            offset: Number of records to skip
            fields: List of fields to include in the response (only for return_type="dict")
            override_dto: Optional DTO class override
            check_permissions: Whether to apply permission filtering (defaults to True)
            minimum_role: Minimum role required for team access (defaults to None)
            include: Relationship paths to load onto each record, under the
                requester's own VIEW rule (``load_visible_includes``)
            include_deleted: Also return soft-deleted rows (a sync's tombstones),
                still only those the requester may VIEW
            partition_by: ``(column, limit, offset)``: at most ``limit`` rows
                per value of ``column`` (a parent's children), in id order
                after the first ``offset``, counted among the rows this read
                returns; ordered by ``column`` then id unless ``order_by``
                says otherwise
            **kwargs: Additional filter criteria

        Returns:
            List of records in the specified return format
        """
        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        validate_columns(cls, **kwargs)

        # Validate fields parameter
        if fields and return_type != "dict":
            raise HTTPException(
                status_code=400,
                detail="Fields parameter can only be used with return_type='dict'",
            )

        # Validate that fields exist on the model
        validate_fields(cls, fields)

        # Use injected database session and manager from decorator
        # db and db_manager are already available from @with_session
        declarative_base = db_manager.Base

        # cls is already the SQLAlchemy model class
        db_cls = cls

        if not include_deleted:
            filters = _apply_soft_delete_filter(db_cls, requester_id, filters)

        # Apply permission filter
        perm_filter = generate_permission_filter(
            requester_id,
            cls,
            db,
            declarative_base,
            PermissionType.VIEW,
            db_manager=db_manager,
            include_deleted=include_deleted,
        )  # Default VIEW for list
        if perm_filter is not None:
            filters = [*filters, perm_filter]

        if partition_by is not None:
            column, per_partition, skipped = partition_by
            filters = [
                *filters,
                _partition_window(
                    db, db_cls, joins, filters, kwargs, column, per_partition, skipped
                ),
            ]
            if order_by is None:
                order_by = [column, db_cls.id]  # type: ignore[attr-defined]

        query = build_query(
            db, db_cls, joins, options, filters, order_by, limit, offset, **kwargs
        )

        # Tombstones when asked for (a sync, still under the VIEW filter
        # above), or ROOT's inside audit_reads (an admin's audit listing).
        if _should_include_deleted(db_cls, requester_id, include_deleted):
            query = query.execution_options(include_deleted=True)

        # Fetch records based on filtered query
        to_return = query.all()
        record_read(getattr(db_cls, "__tablename__", db_cls.__name__), len(to_return))
        load_visible_includes(db, db_manager, requester_id, to_return, include)

        return db_to_return_type(  # type: ignore[return-value]
            to_return,
            return_type,
            get_dto_class(cls, override_dto),
            fields=fields,
            reader=(requester_id, model_registry),
        )


class SoftDeleteMixin:
    """Soft-delete primitive: tags an entity for DB-layer soft-delete enforcement.

    How to use:
        Inherit from `SoftDeleteMixin` (directly or transitively via `UpdateMixin`)
        on any SQLAlchemy model that should hide rows whose `deleted_at` is set.
        The ``do_orm_execute`` listener (``_soft_delete_criteria``) adds
        `deleted_at IS NULL` to every ORM read of tagged tables, legacy
        queries, 2.0 selects and relationship loads alike. Call `entity.soft_delete(session)`
        to tombstone a row. To see tombstoned rows for admin/audit work, wrap the
        access in `with include_deleted(session): ...` or pass
        `query.execution_options(include_deleted=True)`. The mixin replaces every
        BLL-side `if record.deleted_at: ...` workaround — those are removed once
        the model inherits this mixin.

    Example:
        class User(Base, BaseMixin, SoftDeleteMixin):
            __tablename__ = "users"
            email = Column(String, nullable=False)

        # Default queries hide soft-deleted users:
        session.query(User).all()  # WHERE deleted_at IS NULL injected

        # Admin bypass:
        with include_deleted(session):
            all_rows = session.query(User).all()  # tombstones included
    """

    __soft_delete__ = True

    @declared_attr
    def deleted_at(cls):
        return Column(DateTime, default=None, nullable=True, index=True)

    def soft_delete(self, db: Session) -> None:
        """Tombstone this row by setting `deleted_at = now(UTC)` and committing."""
        self.deleted_at = datetime.now(timezone.utc)
        db.add(self)
        db.commit()


@contextmanager
def include_deleted(db: Session):
    """Session-scoped bypass: expose soft-deleted rows for admin queries.

    Inside the `with` block, queries built from `db` skip the
    `deleted_at IS NULL` auto-filter. Restores prior state on exit.
    """
    prior = db.info.get("include_deleted", False)
    db.info["include_deleted"] = True
    try:
        yield db
    finally:
        db.info["include_deleted"] = prior


def _filtered_deleted_at_columns(query: Any) -> List[ColumnClause]:
    """The ``deleted_at`` columns ``query``'s own WHERE clause names, so the
    auto-filter leaves an entity whose tombstones the query already decides
    on (``deleted_at IS NOT NULL``, an explicit ``IS NULL``) as it is.

    Subqueries are not entered: a ``deleted_at`` there belongs to another
    read (a permission filter's live teams, a parent's tombstone), and
    counting it once skipped the filter for every entity of the query, so
    its deleted rows came back. Skipping them also keeps this walk off the
    permission filter's CTEs, which every query compile would otherwise
    traverse."""
    whereclause = query.whereclause
    found: List[ColumnClause] = []
    if whereclause is None:
        return found
    pending: List[Any] = [whereclause]
    while pending:
        element = pending.pop()
        if isinstance(element, _SUBQUERIES):
            continue
        if isinstance(element, ColumnClause):
            if element.key == "deleted_at":
                found.append(element)
            continue
        pending.extend(element.get_children())
    return found


# The expressions that read another set of rows (a subquery, a CTE, a
# table): a WHERE clause's own columns are found without entering them.
_SUBQUERIES = (SelectBase, ScalarSelect, FromClause)


@event.listens_for(Session, "do_orm_execute")
def _soft_delete_criteria(state: ORMExecuteState) -> None:
    """Leave soft-deleted rows out of every ORM read: a legacy ``Query``, a
    2.0 ``select()`` through ``execute``/``scalars``, and the lazy and
    selectin loads of relationships, wherever a ``SoftDeleteMixin`` entity
    appears in the statement (its FROM, a join, a subquery, an alias).

    Opt-outs: ``include_deleted`` as an execution option (ROOT's audit
    reads, a sync's tombstones) or in ``session.info`` (``include_deleted``
    context manager); an entity whose own ``deleted_at`` the statement's
    WHERE already names (``deleted_at IS NOT NULL``) is left to that
    condition. A column refresh of an object already loaded is not a read
    of new rows and is not filtered.

    This replaces a ``before_compile`` hook that only legacy ``Query``
    objects fired, so 2.0 selects and relationship loads returned
    tombstones."""
    if not state.is_select or state.is_column_load:
        return
    if state.execution_options.get("include_deleted", False):
        return
    if state.session.info.get("include_deleted", False):
        return
    statement = state.statement
    entities = _soft_delete_entities(statement)
    filtered = _filtered_deleted_at_columns(statement) if entities else []
    excluded = {
        inspect(entity).mapper.class_
        for entity in entities
        if any(
            column.shares_lineage(entity.deleted_at.expression) for column in filtered
        )
    }
    if not excluded:
        state.statement = statement.options(
            with_loader_criteria(
                SoftDeleteMixin,
                lambda cls: cls.deleted_at.is_(None),
                include_aliases=True,
            )
        )
        return
    for cls in {inspect(entity).mapper.class_ for entity in entities} - excluded:
        statement = statement.options(
            with_loader_criteria(
                cls, lambda cls: cls.deleted_at.is_(None), include_aliases=True
            )
        )
    state.statement = statement


def _soft_delete_entities(statement: Any) -> List[Any]:
    """The ``SoftDeleteMixin`` entities (classes or aliases) a statement
    selects."""
    found = []
    for description in getattr(statement, "column_descriptions", ()):
        entity = description.get("entity") if isinstance(description, dict) else None
        if (
            entity is not None
            and getattr(entity, "__soft_delete__", False)
            and hasattr(entity, "deleted_at")
        ):
            found.append(entity)
    return found


class UpdateMixin(SoftDeleteMixin):
    """Adds update and delete hooks to the hooks registry.

    Inherits `SoftDeleteMixin` so the `deleted_at` column and DB-layer filter
    apply to every model that uses `UpdateMixin`.
    """

    # Initialize hooks for update and delete
    @classmethod
    def _initialize_update_hooks(cls):
        """Initialize update and delete hooks for this class if not already present"""
        hooks = get_hooks_for_class(cls)

        # Only add the keys if they don't exist yet
        if "update" not in hooks:
            hooks["update"] = HookDict({"before": [], "after": []})
        if "delete" not in hooks:
            hooks["delete"] = HookDict({"before": [], "after": []})

        return hooks

    @declared_attr
    def updated_at(cls):
        return Column(DateTime, default=utc_now, onupdate=utc_now)

    @declared_attr
    def updated_by_user_id(cls):
        # Use String type for user ID references for consistency
        return Column(String, nullable=True)

    @classmethod
    @with_session
    def update(
        cls: Type[T],
        requester_id: str,
        model_registry,
        new_properties=None,
        return_type: Literal["db", "dict", "dto", "model"] = "dict",
        filters=[],
        fields=[],
        override_dto: Optional[Type[DtoT]] | None = None,
        check_permissions=True,
        allow_nonexistent: bool = False,
        **kwargs,
    ) -> T:
        """Update a database entity with new properties.

        A request holding this row to the version its client read (If-Match)
        locks the row, and a version it no longer matches raises
        ``StaleVersionError`` before anything is written.
        """
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            PermissionType,
            is_any_internal_id,
            is_root_id,
            is_system_id,
        )

        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        # Validate fields parameter
        validate_fields(cls, fields)

        entity = _write_target(
            cls,
            db,
            db_manager,
            requester_id,
            PermissionType.EDIT,
            filters,
            check_permissions,
            kwargs,
            allow_nonexistent,
            purpose="update",
            action_verb="modify",
            multiple=HTTPException(
                status_code=403,
                detail=f"Permission denied: Multiple {cls.__name__} matched query criteria",
            ),
        )
        if entity is None:
            return None  # type: ignore[return-value]

        # Copy updated properties to avoid modifying the input
        updated = dict(new_properties)

        # Moving a record into a team takes a live membership of it, as
        # creating one there does.
        if "team_id" in updated and str(updated["team_id"] or "") != str(
            getattr(entity, "team_id", None) or ""
        ):
            from zephyrex.database.StaticPermissions import may_name_team

            if not may_name_team(requester_id, cls, updated["team_id"], db):
                raise HTTPException(
                    status_code=403,
                    detail=f"Not authorized to move {cls.__name__} into that team",
                )

        # Ensure created_by_user_id and id cannot be modified
        if "created_by_user_id" in updated:
            del updated["created_by_user_id"]
        if "id" in updated:
            del updated["id"]

        # Set updated_by_user_id and updated_at
        if hasattr(cls, "updated_by_user_id"):
            updated["updated_by_user_id"] = requester_id
        if hasattr(cls, "updated_at"):
            updated["updated_at"] = utc_now()

        # Get hooks for before_update
        hooks = cls.hooks  # type: ignore[attr-defined]
        if "update" in hooks and "before" in hooks["update"]:
            before_hooks = hooks["update"]["before"]
            if before_hooks:
                hook_dict = HookDict(updated)
                for hook in before_hooks:
                    hook(hook_dict, db)
                # Extract updates from the hook dict
                updated = {k: v for k, v in hook_dict.items()}

        # Apply updates
        for key, value in updated.items():
            setattr(entity, key, value)

        # Commit changes
        db.commit()
        db.refresh(entity)

        # Get hooks for after_update
        hooks = cls.hooks["update"]["after"]  # type: ignore[attr-defined]
        if hooks:
            for hook in hooks:
                hook(entity, updated, db)

        # Convert to requested return type
        return db_to_return_type(entity, return_type, override_dto, fields, reader=(requester_id, model_registry))  # type: ignore[arg-type, return-value]

    @classmethod
    @with_session
    def touch(
        cls,
        requester_id: str,
        model_registry,
        id: str,
        values: Dict[str, Any],
        increasing: Optional[str] = None,
        **kwargs,
    ) -> bool:
        """Write bookkeeping on one live row without making it a new version.

        Bookkeeping is what the server records about a row's use (when a key
        was last used, a session's last activity, a trigger's fire count),
        not an edit to it. ``update`` moves ``updated_at``, the version a
        client's If-Match names, so a stamp would make every page that read
        the row stale by itself. ``touch`` is one ``UPDATE`` that leaves
        ``updated_at`` and ``updated_by_user_id`` as they are, runs no hooks
        and checks no If-Match.

        Only ROOT or SYSTEM may touch, and only columns the model declares as
        bookkeeping (``json_schema_extra={"bookkeeping": True}``): a real
        field written this way would dodge versioning, so any other column
        raises ``ValueError``.

        ``increasing`` names a column in ``values`` the write may only raise:
        the row is written only where its stored value is NULL or lower, in
        the same statement, so a replayed lower value (a WebAuthn signature
        counter) is refused even against a concurrent write.

        Returns whether the row was written: False when it is missing,
        deleted, or ``increasing`` refused the value.

        Use it only on a row a client edits through an If-Match route; a
        row only workers write keeps ``update``. Nothing is encrypted for
        the caller: a secret column arrives already encrypted, as it would
        for ``update``. The row keeps its ETag, so a GET with If-None-Match
        may answer 304 over a newer bookkeeping value; that is accepted.
        See ``DB.Patterns.md`` (Bookkeeping Writes).
        """
        from zephyrex.database.StaticPermissions import is_server_id

        db = kwargs.pop("db")
        kwargs.pop("db_manager")
        if kwargs:
            raise TypeError(f"touch() got unexpected arguments {sorted(kwargs)}")
        if not is_server_id(requester_id):
            raise HTTPException(
                status_code=403,
                detail=f"Only the server may touch {cls.__name__}",
            )
        if not values:
            raise ValueError("touch() needs at least one column to write")
        table = cls.__table__  # type: ignore[attr-defined]
        for name in values:
            column = table.c.get(name)
            if column is None or column.info.get("bookkeeping") is not True:
                raise ValueError(
                    f"{cls.__name__}.{name} is not declared bookkeeping; "
                    "write it with update()"
                )
        if increasing is not None and increasing not in values:
            raise ValueError(f"increasing={increasing!r} is not among the values")

        statement = update(table).where(table.c.id == id)
        if "deleted_at" in table.c:
            statement = statement.where(table.c.deleted_at.is_(None))
        if increasing is not None:
            current = table.c[increasing]
            statement = statement.where(
                or_(current.is_(None), current < values[increasing])
            )
        # A column's onupdate (updated_at's) fires for any UPDATE that does
        # not set it: setting it to itself keeps the stored value.
        unchanged = {
            column.name: column
            for column in table.c
            if column.onupdate is not None and column.name not in values
        }
        result = db.execute(statement.values(**values, **unchanged))
        db.commit()
        return bool(result.rowcount)

    # `deleted_at` is provided by SoftDeleteMixin (parent of UpdateMixin)
    # so the DB-layer auto-filter applies uniformly.

    @declared_attr
    def deleted_by_user_id(cls):
        # Use String type for user ID references for consistency
        return Column(String, nullable=True)

    @classmethod
    @with_session
    def delete(
        cls: Type[T],
        requester_id: str,
        model_registry,
        filters=[],
        check_permissions=True,
        allow_nonexistent: bool = False,
        **kwargs,
    ):
        """
        Soft delete a database entity by setting deleted_at and deleted_by_user_id.
        Enforces permission checks and system flag restrictions, and the
        version the request's If-Match names (see ``update``).
        """
        from zephyrex.database.StaticPermissions import (
            PermissionResult,
            PermissionType,
            administers_team,
            is_any_internal_id,
            referenced_class,
            is_root_id,
            is_server_id,
            is_system_id,
        )

        # Extract db and db_manager from kwargs (injected by decorator)
        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")

        # Use injected database session and manager from decorator
        # db and db_manager are already available from @with_session
        declarative_base = db_manager.Base

        entity = _write_target(
            cls,
            db,
            db_manager,
            requester_id,
            PermissionType.DELETE,
            filters,
            check_permissions,
            kwargs,
            allow_nonexistent,
            purpose="deletion",
            action_verb="delete",
            multiple=HTTPException(
                status_code=500, detail=f"Multiple {cls.__name__} found"
            ),
        )
        if entity is None:
            return

        # Non-system users can only delete records they created, except
        # that an admin of the record's team may delete it: the DELETE
        # permission filter already admitted them for that reason. The team
        # is the record's own or, for a child record (an agent's ability, a
        # provider instance's setting), one its permission_references lead
        # to, as the filter follows them.
        def _owning_team_ids() -> List[Any]:
            seen: List[Any] = []
            pending: List[Any] = [entity]
            visited: set = set()
            while pending:
                record = pending.pop()
                key = (type(record).__name__, getattr(record, "id", None))
                if key in visited:
                    continue
                visited.add(key)
                team_id = getattr(record, "team_id", None)
                if team_id and team_id not in seen:
                    seen.append(team_id)
                refs = list(getattr(record, "permission_references", None) or [])
                if not refs and getattr(record, "permission_reference", None):
                    refs = [record.permission_reference]
                for ref_name in refs:
                    parent_id = getattr(record, f"{ref_name}_id", None)
                    parent_cls = referenced_class(type(record), ref_name)
                    if parent_id is None or parent_cls is None:
                        continue
                    parent = db.query(parent_cls).filter_by(id=parent_id).first()
                    if parent is not None and not getattr(parent, "deleted_at", None):
                        pending.append(parent)
            return seen

        if hasattr(entity, "created_by_user_id"):
            if (
                entity.created_by_user_id is not None
                and entity.created_by_user_id != requester_id
                and not is_server_id(requester_id)
                and not any(
                    administers_team(db, declarative_base, requester_id, team_id)
                    for team_id in _owning_team_ids()
                )
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Only the creator can delete this record",
                )
        # Get hooks for before_delete
        hooks = cls.hooks  # type: ignore[attr-defined]
        if "delete" in hooks and "before" in hooks["delete"]:
            before_hooks = hooks["delete"]["before"]
            if before_hooks:
                for hook in before_hooks:
                    hook(entity, db)

        # Set deleted fields
        if hasattr(cls, "deleted_at"):
            from datetime import datetime, timezone

            setattr(entity, "deleted_at", datetime.now(timezone.utc))
        if hasattr(cls, "deleted_by_user_id"):
            setattr(entity, "deleted_by_user_id", _deleted_by(requester_id))

        # Commit changes
        db.commit()

        # Get hooks for after_delete
        hooks = cls.hooks["delete"]["after"]  # type: ignore[attr-defined]
        if hooks:
            for hook in hooks:
                hook(entity, db)

    @classmethod
    @with_session
    def delete_where(
        cls: Type[T],
        requester_id: str,
        model_registry,
        filters=(),
        check_permissions=True,
        **kwargs,
    ) -> int:
        """Soft-delete every live row matching ``filters`` (and ``kwargs``)
        that ``delete`` would let the requester delete, in one UPDATE and one
        commit; returns how many it deleted. A second call deletes none.

        The rules are ``delete``'s: the DELETE permission filter, system-
        flagged models for ROOT/SYSTEM only, and, for anyone else, only rows
        they created (or with no creator); SYSTEM does not delete ROOT's.
        A model with delete hooks, or a request holding a write to an
        If-Match version of this table, takes ``delete``'s per-row path
        instead (hooks run, versions are checked), still in this one
        session and commit."""
        from zephyrex.database.StaticPermissions import (
            PermissionType,
            generate_permission_filter,
            is_root_id,
            is_system_id,
        )
        from zephyrex.lib.Preconditions import _open_expectations

        db = kwargs.pop("db")
        db_manager = kwargs.pop("db_manager")
        validate_columns(cls, **kwargs)
        _require_system_user(cls, requester_id, "delete")

        conditions = [*filters, *(getattr(cls, k) == v for k, v in kwargs.items())]
        if hasattr(cls, "deleted_at"):
            conditions.append(cls.deleted_at.is_(None))  # type: ignore[attr-defined]
        if check_permissions:
            conditions.append(
                generate_permission_filter(
                    requester_id,
                    cls,
                    db,
                    db_manager.Base,
                    PermissionType.DELETE,
                    db_manager=db_manager,
                )
            )
        if hasattr(cls, "created_by_user_id"):
            creator = cls.created_by_user_id  # type: ignore[attr-defined]
            if is_system_id(requester_id):
                conditions.append(or_(creator.is_(None), creator != env("ROOT_ID")))
            elif not is_root_id(requester_id):
                conditions.append(or_(creator.is_(None), creator == requester_id))

        hooks = cls.hooks.get("delete", {})  # type: ignore[attr-defined]
        bound = _open_expectations()
        if (
            hooks.get("before")
            or hooks.get("after")
            or (bound is not None and bound.table == cls.__tablename__)  # type: ignore[attr-defined]
        ):
            return _delete_each(cls, db, requester_id, conditions, hooks)

        values: Dict[str, Any] = {}
        if hasattr(cls, "deleted_at"):
            values["deleted_at"] = datetime.now(timezone.utc)
        if hasattr(cls, "deleted_by_user_id"):
            values["deleted_by_user_id"] = _deleted_by(requester_id)
        statement = (
            update(cls)
            .where(*conditions)
            .values(values)
            .execution_options(synchronize_session=False)
        )
        # Count by RETURNING where the dialect has it: the DELETE filter's
        # team-hierarchy CTEs render as ``WITH RECURSIVE ... UPDATE``, which
        # Python 3.11's sqlite3 does not recognise as DML, so its rowcount
        # is -1.
        if db.get_bind().dialect.update_returning:
            key = cls.__mapper__.primary_key[0]  # type: ignore[attr-defined]
            deleted = len(db.execute(statement.returning(key)).all())
        else:
            deleted = db.execute(statement).rowcount
        db.commit()
        return int(deleted)


class ParentMixin:
    @declared_attr
    def parent_id(cls):
        # Use String type for self-referential parent IDs for consistency
        return Column(
            String,
            ForeignKey(f"{cls.__tablename__}.id"),
            nullable=True,
            index=True,
        )

    @declared_attr
    def parent(cls):
        return relationship(
            cls,
            remote_side=[cls.id],
            backref="children",
            primaryjoin=lambda: cls.id == cls.parent_id,
        )


class ImageMixin:
    @declared_attr
    def image_url(cls):
        return Column(String, nullable=True, comment="URL of the image")


class _OptionalRefMixin:
    """Base class for optional reference mixins"""

    pass


def create_reference_mixin(target_entity, **kwargs):
    """
    Create a reference mixin class for a target entity.

    This function dynamically generates a reference mixin class for an entity,
    which provides a standard way to create foreign key relationships and
    associated SQLAlchemy relationships. Each generated mixin includes both
    a required version (non-nullable foreign key) and an Optional inner class
    (nullable foreign key).

    Args:
        target_entity: The target entity class to reference
        **kwargs: Additional parameters:
            - comment: Optional comment for the foreign key
            - backref_name: Custom backref name (defaults to tablename)
            - nullable: Whether the non-Optional version should be nullable (defaults to False)

    Returns:
        type: A reference mixin class with an Optional inner class

    Example:
        ```python
        # Create a reference mixin for the User entity
        UserRefMixin = create_reference_mixin(User)

        # Use the mixin in a new entity class (required user relationship)
        class Document(Base, BaseMixin, UserRefMixin):
            __tablename__ = "documents"
            title = Column(String, nullable=False)
            content = Column(String)

        # Use the Optional version for nullable relationships
        class Comment(Base, BaseMixin, UserRefMixin.Optional):
            __tablename__ = "comments"
            text = Column(String, nullable=False)

        # Create a customized reference mixin
        CustomUserRefMixin = create_reference_mixin(
            User,
            comment="Reference to the document owner",
            backref_name="owned_documents",
            nullable=True  # Even the non-Optional version will be nullable
        )
        ```
    """
    entity_name = target_entity.__name__
    lower_name = entity_name.lower()
    comment = kwargs.get("comment", None)
    backref_name = kwargs.get("backref_name", None)
    nullable = kwargs.get("nullable", False)

    # Define the main mixin class
    class RefMixin:
        """Reference mixin for providing a relationship to another entity."""

        pass

    # Create and set the ID attribute
    @declared_attr
    def id_attr(cls):
        fk_kwargs = {}
        if comment:
            fk_kwargs["comment"] = comment
        return cls.create_foreign_key(target_entity, nullable=nullable, **fk_kwargs)

    # Set the foreign key attribute
    setattr(RefMixin, f"{lower_name}_id", id_attr)

    # Create and set the relationship attribute
    @declared_attr
    def rel_attr(cls):
        # Use provided backref_name or generate one based on the class's tablename
        # This will be evaluated at class definition time
        if backref_name is not None:
            backref_val = backref_name
        else:
            # Get the tablename from the class that's using this mixin
            backref_val = cls.__tablename__ if hasattr(cls, "__tablename__") else None

        return relationship(
            target_entity.__name__,
            backref=backref_val,
        )

    # Set the relationship attribute
    setattr(RefMixin, lower_name, rel_attr)

    # Set proper class name and module
    RefMixin.__name__ = f"{entity_name}RefMixin"
    RefMixin.__module__ = "zephyrex.database.AbstractDatabaseEntity"

    # Define the optional variant
    class OptionalRefMixin:
        """Optional reference mixin where the foreign key is nullable."""

        pass

    # Create and set the nullable ID attribute
    @declared_attr
    def opt_id_attr(cls):
        fk_kwargs = {}
        if comment:
            fk_kwargs["comment"] = comment
        return cls.create_foreign_key(
            target_entity, **fk_kwargs
        )  # nullable=True by default

    # Set the foreign key attribute for the optional variant
    setattr(OptionalRefMixin, f"{lower_name}_id", opt_id_attr)

    # Create the relationship for the optional variant
    @declared_attr
    def opt_rel_attr(cls):
        # Use provided backref_name or generate one based on the class's tablename
        if backref_name is not None:
            backref_val = backref_name
        else:
            # Get the tablename from the class that's using this mixin
            backref_val = cls.__tablename__ if hasattr(cls, "__tablename__") else None

        return relationship(
            target_entity.__name__,
            backref=backref_val,
        )

    # Set the relationship attribute for the optional variant
    setattr(OptionalRefMixin, lower_name, opt_rel_attr)

    # Set proper class name and module
    OptionalRefMixin.__name__ = f"_{entity_name}Optional"
    OptionalRefMixin.__module__ = "zephyrex.database.AbstractDatabaseEntity"

    # Attach the optional variant to the main mixin
    RefMixin.Optional = OptionalRefMixin

    return RefMixin


def db_call(db_cls: Any, name: str) -> Any:
    """``db_cls``'s classmethod ``name`` (``count``, ``list``, ``get`` ...),
    bound to ``db_cls``, even when a column of the same name shadows it.

    A model field named like a BaseMixin classmethod (an inventory's
    ``count``) becomes an instrumented attribute on the DB class, so
    ``db_cls.count(...)`` calls the column and fails. Code that runs on an
    arbitrary model calls through this instead."""
    for klass in type.mro(db_cls):
        attribute = klass.__dict__.get(name)
        if isinstance(attribute, (classmethod, staticmethod)):
            return attribute.__get__(None, db_cls)
    raise AttributeError(f"{db_cls.__name__} has no classmethod {name!r}")


def _shadowed_classmethods(class_: Any, names: Iterable[str]) -> List[str]:
    """The ``names`` that are classmethods of ``class_``'s bases."""
    bases = type.mro(class_)[1:]
    return sorted(
        name
        for name in names
        if any(
            isinstance(base.__dict__.get(name), (classmethod, staticmethod))
            for base in bases
        )
    )


@event.listens_for(BaseMixin, "after_mapper_constructed", propagate=True)
def _warn_on_shadowed_classmethods(mapper: Any, class_: Any) -> None:
    """Name every column that shadows one of the model's classmethods: calls
    through the class reach the column, and only ``db_call`` reaches the
    method."""
    shadowed = _shadowed_classmethods(class_, mapper.columns.keys())
    if shadowed:
        logger.warning(
            "%s: field(s) %s shadow the classmethod(s) of the same name; "
            "call them through db_call(%s, name)",
            class_.__name__,
            ", ".join(shadowed),
            class_.__name__,
        )

# SPDX-License-Identifier: AGPL-3.0-or-later
import inspect
from decimal import Decimal
from enum import Enum
from typing import (
    Any,
    Dict,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
    Type,
    get_args,
    get_origin,
    get_type_hints,
)

from zephyrex.lib import Naming
from pydantic import BaseModel
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
)
from sqlalchemy.ext.declarative import declared_attr
from sqlalchemy.orm import relationship

from zephyrex.database.AbstractDatabaseEntity import BaseMixin, ImageMixin, UpdateMixin
from zephyrex.database.IdentifierNames import fit_identifier
from zephyrex.lib.AbstractPydantic2 import default_name_processor
from zephyrex.lib.Logging import logger
from zephyrex.lib.TypeUnions import is_optional as is_optional_annotation
from zephyrex.lib.TypeUnions import non_none_args
from zephyrex.pydantic2.util import (
    PRIMARY_KEY_FIELD,
    is_reference_field_name,
    reference_relationship_name,
    reference_target_model_name,
)
from zephyrex.pydantic2.registry import ModelRegistry
from zephyrex.pydantic2.sqlalchemy._const import RESERVED_SQLALCHEMY_NAMES, TYPE_MAPPING
from zephyrex.pydantic2.sqlalchemy.mixins import ParentRelationshipMixin

# A model's access rules that live on its database class: the references
# through which it inherits access, and whether the rows SYSTEM writes are
# every user's to view (shared_when_system), whether its team_id names an
# audience rather than the team it belongs to (team_id_names_audience), and
# whether only ROOT and SYSTEM write it (server_written).
# (create_permission_reference stays on the Pydantic model; the classes
# that declare it check creates themselves.)
PERMISSION_CLASS_ATTRIBUTES = (
    "permission_references",
    "shared_when_system",
    "team_id_names_audience",
    # Written by ROOT and SYSTEM alone; reads as any model's (finding 11b).
    "server_written",
)


def _sanitize_field_name(field_name: str) -> str:
    """
    Sanitize field names to avoid conflicts with SQLAlchemy reserved names.

    Args:
        field_name: Original field name

    Returns:
        Sanitized field name
    """
    from zephyrex.lib.AbstractPydantic2 import NameProcessor

    return NameProcessor.sanitize_name(field_name, RESERVED_SQLALCHEMY_NAMES)


def clear_registry_cache() -> None:
    """Reverse every extension applied to a Pydantic target model.

    E.g. payment's ``external_payment_id`` on ``UserModel``. The extension
    system mutates target ``model_fields`` in place, so without this reset a
    test that loads payment leaves the column on ``UserModel`` for the next
    test running in the same worker process. SQLAlchemy models are cached
    per declarative base, so a fresh app's base starts empty.
    """
    from zephyrex.pydantic2.sqlalchemy.extensions import (
        _EXTENSION_REGISTRY_COMPAT,
        _undo_model_extension,
    )

    # Walk the compat registry and undo every applied extension on its
    # target model. The compat registry tracks extension classes by
    # qualified name; we resolve the target on the extension class
    # itself (``_extension_target``) since the decorator stores it.
    import importlib

    targets_to_reset = set()
    for target_key in list(_EXTENSION_REGISTRY_COMPAT.keys()):
        try:
            module_name, class_name = target_key.rsplit(".", 1)
            module = importlib.import_module(module_name)
            target_model = getattr(module, class_name, None)
            if target_model is not None:
                targets_to_reset.add(target_model)
        except (ImportError, ValueError, AttributeError):
            continue
    for target_model in targets_to_reset:
        _undo_model_extension(target_model)


# Note: set_base_model function removed - was deprecated singleton pattern
# Pass base_model parameter directly to create_sqlalchemy_model instead

# Note: register_model function removed - models now use isolated ModelRegistry from app state


def _reference_target_candidates(entity_name: str) -> List[str]:
    """Class names a ``<entity_name>_id`` reference may target, most specific
    first: the whole name (``owner_user`` -> ``OwnerUserModel``), then each
    shorter tail of it (``UserModel``), so ``owner_user_id`` reaches the user
    table when no ``OwnerUser`` model exists."""
    whole = Naming.pascalcase(entity_name)
    candidates = [f"{whole}Model", whole, f"{whole}Entity", f"{whole}Table"]
    segments = entity_name.split("_")
    for index in range(1, len(segments)):
        tail = Naming.pascalcase("_".join(segments[index:]))
        candidates += [f"{tail}Model", tail]
    return candidates


def _bound_reference_target(
    entity_name: str, bound_models: Dict[str, Type[BaseModel]]
) -> Optional[Type[BaseModel]]:
    """The model a reference targets, among the models bound to the registry
    being built. Only those: a same-named class anywhere else in the process
    (another app's extension, a test module) has no table here."""
    for candidate in _reference_target_candidates(entity_name):
        for name in (candidate, f"{candidate}Model"):
            model = bound_models.get(name)
            if model is not None:
                return model
    return None


def _declared_reference_target(
    pydantic_model: Type[BaseModel], entity_name: str
) -> Optional[Type[BaseModel]]:
    """The model a reference names itself: ``ShelfModel.Reference`` adds
    ``shelf_id`` beside ``shelf: Optional[ShelfModel]``, so the target is
    known before (or without) the registry binding it. A bare ``*_id`` field
    (``created_by_user_id``) declares none."""
    field = getattr(pydantic_model, "model_fields", {}).get(entity_name)
    if field is None:
        return None
    pending = [field.annotation]
    while pending:
        hint = pending.pop()
        if isinstance(hint, type):
            if issubclass(hint, BaseModel):
                return hint
            continue
        pending.extend(get_args(hint))
    return None


def get_relationship_target(entity_class_name: str) -> str:
    """
    Get the appropriate target string for a relationship.

    Args:
        entity_class_name: The name of the target entity class

    Returns:
        A string suitable for use as the target in a relationship

    Note: Global registries removed - this now always returns the simple class name.
    SQLAlchemy will resolve it at runtime.
    """
    # Without global registries, we just return the class name
    # SQLAlchemy will resolve it at runtime
    return entity_class_name


def _extract_mixin_classes(pydantic_model: Type[BaseModel]) -> List[Type[Any]]:
    """
    Extract SQLAlchemy mixin classes from Pydantic model inheritance.

    Args:
        pydantic_model: The Pydantic model class

    Returns:
        List of SQLAlchemy mixin classes
    """
    base_classes: List[Type[Any]] = []

    # Always include BaseMixin as it provides essential CRUD methods
    base_classes.append(BaseMixin)

    if hasattr(pydantic_model, "__bases__"):
        for base in pydantic_model.__bases__:
            base_name = base.__name__

            # Handle both direct and .Optional variants
            if base_name == "ApplicationModel" or (
                hasattr(base, "__qualname__")
                and base.__qualname__.startswith("ApplicationModel")
            ):
                # BaseMixin is already included above
                pass
            elif base_name == "UpdateMixinModel" or (
                hasattr(base, "__qualname__")
                and base.__qualname__.startswith("UpdateMixinModel")
            ):
                base_classes.append(UpdateMixin)
            elif base_name == "ImageMixinModel" or (
                hasattr(base, "__qualname__")
                and base.__qualname__.startswith("ImageMixinModel")
            ):
                base_classes.append(ImageMixin)
            elif base_name == "ParentMixinModel" or (
                hasattr(base, "__qualname__")
                and base.__qualname__.startswith("ParentMixinModel")
            ):
                # Use our fixed ParentRelationshipMixin instead of ParentMixin
                base_classes.append(ParentRelationshipMixin)
            elif (
                base_name == "Optional"
                and hasattr(base, "__module__")
                and "ImageMixinModel" in base.__module__
            ):
                # Handle ImageMixinModel.Optional case
                base_classes.append(ImageMixin)

    return base_classes


def _get_existing_columns(
    base_classes: List[Type[Any]], base_model: Type[Any]
) -> Set[str]:
    """
    Get columns that are already defined by base classes.

    Args:
        base_classes: List of SQLAlchemy base classes
        base_model: The SQLAlchemy declarative base being used

    Returns:
        Set of column names that already exist
    """
    existing_columns: Set[str] = set()

    for base_class in base_classes:
        if hasattr(base_class, "__table__") and not isinstance(
            base_class, type(base_model)
        ):
            # Get columns from an already mapped class
            existing_columns.update(col.name for col in base_class.__table__.columns)
        elif hasattr(base_class, "__dict__"):
            # Get columns from a mixin class
            for key, value in base_class.__dict__.items():
                if isinstance(value, Column):
                    existing_columns.add(key)
                elif isinstance(value, declared_attr) and key != "__tablename__":
                    # For declared_attr, assume it returns a Column unless it's __tablename__
                    # We don't need to evaluate it - just trust that it's a column
                    if key not in [
                        "__tablename__",
                        "__table_args__",
                        "__mapper_args__",
                    ]:
                        existing_columns.add(key)
                # Check for declared_attr methods that return columns
                elif callable(value) and hasattr(value, "__get__"):
                    # This is likely a descriptor that returns a column
                    existing_columns.add(key)

    return existing_columns


# Fields whose type has no column mapping: (model, field, type), recorded
# before the build refuses them. Every extension's models build without one
# (ModelColumnTypes_test, on SQLite and PostgreSQL, sf-data-17).
FELL_THROUGH: List[Tuple[str, str, str]] = []


def scalar_column_type(owner: str, name: str, field_type: Any) -> Any:
    """The column type of a scalar field: TYPE_MAPPING's; Integer for an int
    subclass (an IntEnum); else String for a value that is text by design (str and its subclasses, an Enum's value,
    a Literal's choices, a Decimal kept exactly as written). Anything else
    has no mapping and is refused (TypeError naming the model, field and
    type): it was stored as String, which is how a ``date`` came to bind
    VARCHAR against its migration's DATE."""
    mapped = TYPE_MAPPING.get(field_type)
    if mapped is not None:
        return mapped
    if get_origin(field_type) is Literal:
        return String
    # An IntEnum's value is an int, and its migration makes an INTEGER
    # (ai_agents' activities.state): the model's column must agree.
    if inspect.isclass(field_type) and issubclass(field_type, int):
        return Integer
    if inspect.isclass(field_type) and issubclass(field_type, (str, Enum, Decimal)):
        return String
    FELL_THROUGH.append((owner, name, repr(field_type)))
    raise TypeError(
        f"{owner or '<model>'}.{name}: no column type for {field_type!r}; "
        "map it in pydantic2.sqlalchemy._const.TYPE_MAPPING"
    )


def _create_column_from_field(
    name: str,
    field_type: Type[Any],
    field_info: Optional[Any] | None = None,
    owner: str = "",
) -> Optional[Column]:
    """
    Create a SQLAlchemy Column from a Pydantic field.

    Args:
        name: Field name
        field_type: Field type (from type annotations)
        field_info: Optional Pydantic field info object

    Returns:
        SQLAlchemy Column or None if it should be skipped
    """
    # Handle Optional types (``Optional[X]`` and ``X | None``) to get the
    # actual type
    actual_field_type: Type[Any] = field_type
    is_optional: bool = is_optional_annotation(field_type)
    if is_optional:
        members = non_none_args(field_type)
        if members:
            actual_field_type = members[0]

    # Skip relationship fields (fields whose type is another Pydantic model)
    if inspect.isclass(actual_field_type) and issubclass(actual_field_type, BaseModel):
        return None

    # Handle List types - check if they contain Pydantic models (navigation properties)
    if get_origin(actual_field_type) in (list, List):
        list_args = get_args(actual_field_type)
        if list_args:
            list_item_type = list_args[0]
            # If the list contains Pydantic models, this is a navigation property, skip it
            if inspect.isclass(list_item_type) and issubclass(
                list_item_type, BaseModel
            ):
                return None
            # If the list contains string references to models (forward references), also skip
            if isinstance(list_item_type, str):
                return None
        # Check for common navigation property names that should be skipped
        if name in ["children", "parent", "items", "records"]:
            return None
        # Otherwise, treat as JSON column
        sa_type = JSON
    elif get_origin(actual_field_type) in (dict, Dict):
        # For Dict types, use JSON type
        sa_type = JSON
    else:
        # Get the SQLAlchemy type for regular types
        sa_type = scalar_column_type(owner, name, actual_field_type)
        if actual_field_type is int and is_big_integer(field_info):
            sa_type = BigInteger  # type: ignore[assignment]

    # Extract field parameters
    params: Dict[str, Any] = {}

    # Default nullable based on Optional status
    params["nullable"] = is_optional

    # Add primary key for id columns
    if name == PRIMARY_KEY_FIELD:
        params["primary_key"] = True
        params["nullable"] = False
        # Ensure proper type for primary key - always use String for IDs
        sa_type = String  # type: ignore[assignment]

    # Force String type for all ID fields (UUID pattern)
    if is_reference_field_name(name) or name == PRIMARY_KEY_FIELD:
        sa_type = String  # type: ignore[assignment]

    if field_info:
        # Extract description/comment from various possible locations
        comment: Optional[str] | None = None

        # Try different ways Pydantic might store the description
        if hasattr(field_info, "description") and field_info.description:
            comment = field_info.description
        elif hasattr(field_info, "json_schema_extra") and field_info.json_schema_extra:
            # Pydantic v2 might store it here
            if (
                isinstance(field_info.json_schema_extra, dict)
                and "description" in field_info.json_schema_extra
            ):
                comment = field_info.json_schema_extra["description"]
        elif hasattr(field_info, "schema") and callable(field_info.schema):
            # Try to get from schema (Pydantic v1)
            try:
                schema = field_info.schema()
                if isinstance(schema, dict) and "description" in schema:
                    comment = schema["description"]
            except (AttributeError, TypeError, ValueError) as e:
                logger.debug(
                    "field schema introspection failed for %r: %s",
                    getattr(field_info, "alias", field_info),
                    e,
                )

        if comment:
            params["comment"] = comment

        # Get default value (compatible with both Pydantic v1 and v2)
        default_value: Optional[Any] | None = None

        # Look for default in various places
        if hasattr(field_info, "default") and field_info.default is not ...:
            default_value = field_info.default
        elif (
            hasattr(field_info, "default_factory")
            and field_info.default_factory is not None
            and field_info.default_factory is not ...
        ):
            try:
                default_value = field_info.default_factory()
            except Exception as e:
                logger.debug(
                    "default_factory invocation failed for %r: %s",
                    getattr(field_info, "alias", field_info),
                    e,
                )

        # Filter out PydanticUndefined values before setting as SQLAlchemy default
        if default_value is not None and default_value is not ...:
            # Import PydanticUndefined if available
            try:
                from pydantic_core import PydanticUndefined
            except ImportError:
                try:
                    from pydantic.fields import PydanticUndefined
                except ImportError:
                    PydanticUndefined = None  # type: ignore[assignment]

            # Only set default if it's not PydanticUndefined
            if PydanticUndefined is None or default_value is not PydanticUndefined:
                params["default"] = default_value

        # Extract constraints
        if hasattr(field_info, "unique") and field_info.unique:
            params["unique"] = True

        # Look for uniqueness in schema extras
        if hasattr(field_info, "json_schema_extra") and isinstance(
            field_info.json_schema_extra, dict
        ):
            if field_info.json_schema_extra.get("unique") is True:
                params["unique"] = True
            # Usage the server records, written with touch() so it makes no
            # new version (see AbstractDatabaseEntity.touch).
            if field_info.json_schema_extra.get("bookkeeping") is True:
                params["info"] = {"bookkeeping": True}

    # Create the column
    return Column(sa_type, **params)


def _resolve_sqlalchemy_model(
    model_registry: Optional["ModelRegistry"], candidate_names: List[str]
) -> Optional[Type[Any]]:
    if model_registry is None:
        return None

    normalized_candidates = {name for name in candidate_names}
    normalized_lower = {name.lower() for name in candidate_names}

    for sqlalchemy_model in model_registry.db_models.values():
        model_name = sqlalchemy_model.__name__
        if (
            model_name in normalized_candidates
            or model_name.lower() in normalized_lower
        ):
            return sqlalchemy_model

    return None


def _queue_pending_relationship(
    model_registry: Optional["ModelRegistry"],
    source_model_name: str,
    relationship_name: str,
    target_candidate_names: List[str],
    relationship_kwargs: Dict[str, Any],
) -> None:
    if model_registry is None:
        return

    pending = getattr(model_registry, "_pending_sqlalchemy_relationships", None)
    if pending is None:
        pending = []
        setattr(model_registry, "_pending_sqlalchemy_relationships", pending)

    pending.append(
        {
            "source_name": source_model_name,
            "attr_name": relationship_name,
            "target_candidates": target_candidate_names,
            "relationship_kwargs": relationship_kwargs,
        }
    )


def _apply_pending_relationships(model_registry: Optional["ModelRegistry"]) -> None:
    if model_registry is None:
        return

    pending = getattr(model_registry, "_pending_sqlalchemy_relationships", None)
    if not pending:
        return

    resolved_indexes: List[int] = []

    for idx, entry in enumerate(pending):
        source_model = _resolve_sqlalchemy_model(model_registry, [entry["source_name"]])
        target_model = _resolve_sqlalchemy_model(
            model_registry, entry["target_candidates"]
        )

        if source_model is None or target_model is None:
            continue

        existing_attr = getattr(source_model, entry["attr_name"], None)
        if existing_attr is not None and hasattr(existing_attr, "property"):
            rel_prop = existing_attr.property
            rel_prop.argument = target_model
            if hasattr(rel_prop, "_setup_entity"):
                try:
                    rel_prop._setup_entity()
                except Exception:
                    pass
        else:
            setattr(
                source_model,
                entry["attr_name"],
                relationship(target_model, **entry["relationship_kwargs"]),
            )

        resolved_indexes.append(idx)

    for idx in reversed(resolved_indexes):
        pending.pop(idx)


def _find_pydantic_model_by_name(
    model_registry: Optional["ModelRegistry"], candidate_names: List[str]
) -> Optional[Type[BaseModel]]:
    if model_registry is None:
        return None

    normalized = set(candidate_names)
    normalized_lower = {name.lower() for name in candidate_names}
    for model in getattr(model_registry, "bound_models", []):
        model_name = model.__name__
        if model_name in normalized or model_name.lower() in normalized_lower:
            return model  # type: ignore[no-any-return]

    return None


def _ensure_pending_relationship_targets(
    model_registry: Optional["ModelRegistry"],
    base_model: Optional[Type[Any]],
) -> None:
    if model_registry is None or base_model is None:
        return

    pending = getattr(model_registry, "_pending_sqlalchemy_relationships", None)
    if not pending:
        return

    for entry in list(pending):
        target_model = _resolve_sqlalchemy_model(
            model_registry, entry["target_candidates"]
        )
        if target_model is not None:
            continue

        pydantic_target = _find_pydantic_model_by_name(
            model_registry, entry["target_candidates"]
        )
        if pydantic_target is None:
            continue

        if pydantic_target in model_registry.db_models:
            continue

        in_progress = getattr(model_registry, "_sqlalchemy_models_in_progress", set())  # type: ignore[var-annotated]
        if pydantic_target in in_progress:
            continue

        create_sqlalchemy_model(
            pydantic_target,
            model_registry,
            base_model=base_model,
        )


def _reference_hints(model: Type[Any], holder: Type[Any]) -> Dict[str, Any]:
    """``get_type_hints(holder)`` while collecting ``model``'s references.

    A hint that does not resolve once dropped the holder's fields without a
    word, so a reference among them got no foreign key: a missing join or
    permission path far from the cause. It is now an error naming the
    model, the class and the reference fields at stake. A class whose
    annotations declare no reference field loses nothing; that is logged as
    a warning and skipped.
    """
    try:
        return get_type_hints(holder)
    except Exception as error:
        declared = [
            name
            for cls in getattr(holder, "__mro__", (holder,))
            for name in vars(cls).get("__annotations__", {})
        ]
        at_stake = sorted({name for name in declared if is_reference_field_name(name)})
        where = getattr(holder, "__qualname__", repr(holder))
        if at_stake:
            raise TypeError(
                f"{model.__name__}: the type hints of {where} do not resolve "
                f"({error}), so its reference fields {at_stake} would get no "
                "foreign key"
            ) from error
        logger.warning(
            "{}: skipping the type hints of {}, which do not resolve ({}); "
            "it declares no reference field",
            model.__name__,
            where,
            error,
        )
        return {}


def _process_reference_fields(
    pydantic_model: Type[BaseModel],
    class_dict: Dict[str, Any],
    existing_columns: Set[str],
    tablename: str,
    bound_models: Dict[str, Type[BaseModel]],
) -> List[Dict[str, Any]]:
    """Collect reference metadata and inject placeholder columns."""

    all_ref_fields: Dict[str, Type[Any]] = {}
    all_optional_fields: Set[str] = set()

    own_ref_fields: Set[str] = set()
    if hasattr(pydantic_model, "Reference") and hasattr(pydantic_model.Reference, "ID"):
        own_ref_fields = set(get_type_hints(pydantic_model.Reference.ID).keys())

    for base in pydantic_model.__bases__:
        if base.__name__ in {"BaseModel", "DatabaseMixin"} or "Mixin" in base.__name__:
            continue

        if hasattr(base, "__name__") and base.__name__ == "ID":
            ref_fields = get_type_hints(base)
            for field_name, field_type in ref_fields.items():
                if field_name not in own_ref_fields:
                    all_ref_fields[field_name] = field_type

            if hasattr(base, "Optional"):
                optional_fields = set(get_type_hints(base.Optional).keys())
                for field_name in optional_fields:
                    if field_name not in own_ref_fields:
                        all_optional_fields.add(field_name)

        elif base.__name__ == "Reference" and hasattr(base, "ID"):
            # A required reference (``OtherModel.Reference``, made by ModelMeta): its id field is a
            # foreign key that may not be null. Without this branch only ``.Optional`` references
            # became foreign keys, so ``group_id`` from ``GroupModel.Reference`` was a plain column
            # (16 Worldviews' migration gate, 2026-11-21).
            for field_name, field_type in _reference_hints(
                pydantic_model, base.ID
            ).items():
                if field_name not in own_ref_fields and is_reference_field_name(
                    field_name
                ):
                    all_ref_fields[field_name] = field_type

        elif hasattr(base, "__qualname__") and (
            "ReferenceModel.Optional" in base.__qualname__
            or base.__name__.endswith("Optional")
        ):
            ref_fields = _reference_hints(pydantic_model, base)
            for field_name, field_type in ref_fields.items():
                if field_name not in own_ref_fields and is_reference_field_name(
                    field_name
                ):
                    all_ref_fields[field_name] = field_type
                    all_optional_fields.add(field_name)

            for parent in getattr(base, "__mro__", ())[1:]:
                # Only a class that declares a reference itself adds one.
                if parent is object or not any(
                    is_reference_field_name(name)
                    for name in vars(parent).get("__annotations__", {})
                ):
                    continue
                parent_fields = _reference_hints(pydantic_model, parent)

                for field_name, field_type in parent_fields.items():
                    if field_name not in own_ref_fields and is_reference_field_name(
                        field_name
                    ):
                        all_ref_fields[field_name] = field_type
                        all_optional_fields.add(field_name)

        elif hasattr(base, "__qualname__") and base.__qualname__.endswith(
            "ReferenceModel"
        ):
            ref_fields = _reference_hints(pydantic_model, base)
            optional_fields = (
                set(_reference_hints(pydantic_model, base.Optional))
                if hasattr(base, "Optional")
                else set()
            )
            for field_name, field_type in ref_fields.items():
                if field_name not in own_ref_fields and is_reference_field_name(
                    field_name
                ):
                    all_ref_fields[field_name] = field_type
                    if field_name in optional_fields:
                        all_optional_fields.add(field_name)

    reference_configs: List[Dict[str, Any]] = []
    # The model being built is a target too: ``users.created_by_user_id``
    # references ``users``, even before (or without) the registry binding
    # ``UserModel``, as when ``UserModel.DB(base)`` runs on a bare base.
    targets = {**bound_models, pydantic_model.__name__: pydantic_model}

    logger.debug(
        "Collected reference fields for {}: {}",
        pydantic_model.__name__,
        list(all_ref_fields.keys()),
    )

    for name, field_type in all_ref_fields.items():
        if not is_reference_field_name(name):
            continue

        entity_name = reference_relationship_name(name)
        entity_class_name = Naming.pascalcase(entity_name)
        entity_class_name_with_model = reference_target_model_name(name)
        is_optional = name in all_optional_fields

        entity_class = _bound_reference_target(
            entity_name, targets
        ) or _declared_reference_target(pydantic_model, entity_name)

        if name in existing_columns:
            logger.debug(
                "Overriding reference column {} to attach foreign key for {}",
                name,
                entity_class_name_with_model,
            )

        ref_table_name: Optional[str]
        if entity_class is not None:
            ref_table_name = default_name_processor.generate_resource_name(
                entity_class.__name__, use_plural=True
            )
            entity_comment_name = entity_class.__name__
        else:
            # No known model: no foreign key. A table named after the field
            # (``created_by_user_id`` -> ``created_by_users``) does not exist,
            # and a foreign key to it fails every create_all on the base.
            ref_table_name = None
            entity_comment_name = entity_class_name

        if entity_name == "parent":
            ref_table_name = tablename
            entity_comment_name = pydantic_model.__name__

        fk_comment_prefix = "Optional foreign key" if is_optional else "Foreign key"

        reference_configs.append(
            {
                "column_name": name,
                "ref_table_name": ref_table_name,
                "is_optional": is_optional,
                "entity_comment_name": entity_comment_name,
            }
        )

        logger.debug(
            "Queued reference column {} on {} referencing {}",
            name,
            pydantic_model.__name__,
            ref_table_name,
        )

        indexed = reference_is_indexed(pydantic_model, name)
        if ref_table_name:
            try:
                class_dict[name] = Column(
                    String,
                    ForeignKey(f"{ref_table_name}.id"),
                    nullable=is_optional,
                    index=indexed,
                    comment=f"{fk_comment_prefix} to {entity_comment_name}",
                )
            except Exception as e:
                class_dict[name] = Column(
                    String,
                    nullable=is_optional,
                    index=indexed,
                    comment=f"{fk_comment_prefix} to {entity_comment_name} (FK error: {str(e)})",
                )
        else:
            class_dict[name] = Column(
                String,
                nullable=is_optional,
                index=indexed,
                comment=f"{fk_comment_prefix} to {entity_class_name} (target unresolved)",
            )

    return reference_configs


def is_big_integer(field_info: Optional[Any]) -> bool:
    """Whether an ``int`` field is stored 64-bit (BIGINT on every dialect):
    it opts in with ``json_schema_extra={"big_integer": True}``. Without it an
    int is ``Integer``, 32-bit on Postgres and MySQL."""
    extra = getattr(field_info, "json_schema_extra", None)
    return isinstance(extra, dict) and extra.get("big_integer") is True


def reference_is_indexed(pydantic_model: Type[BaseModel], name: str) -> bool:
    """Whether the reference column ``name`` gets an index: every one does
    (each ``list(<name>=...)`` and get-by-reference reads it), unless the field
    opts out with ``json_schema_extra={"index": False}``."""
    field = getattr(pydantic_model, "model_fields", {}).get(name)
    extra = getattr(field, "json_schema_extra", None)
    if isinstance(extra, dict) and extra.get("index") is False:
        return False
    return True


def create_sqlalchemy_model(
    pydantic_model: Type[BaseModel],
    model_registry: ModelRegistry,
    tablename: Optional[str] | None = None,
    table_comment: Optional[str] | None = None,
    base_model: Optional[Type[Any]] | None = None,
) -> Type[Any]:
    """
    Create a SQLAlchemy model class from a Pydantic model.

    Args:
        pydantic_model: The Pydantic model to convert
        tablename: Custom table name (optional)
        table_comment: Custom table comment (optional)
        base_model: Custom SQLAlchemy Base class (optional)
        model_registry: Optional ModelRegistry for isolated model tracking (optional)

    Returns:
        SQLAlchemy model class
    """
    from zephyrex.lib.Logging import logger

    # Use provided base model - base_model is required, no singleton fallback
    if base_model is None:
        raise ValueError(
            "base_model parameter is required - no singleton fallback available"
        )

        # Generate table name if not provided
    if not tablename:
        # Use shared name processor for consistent table name generation
        tablename = default_name_processor.generate_resource_name(
            pydantic_model.__name__, use_plural=True
        )

    # Generate table comment if not provided
    if not table_comment:
        table_comment = getattr(pydantic_model, "table_comment", None)
        if not table_comment:
            table_comment = f"Table for {pydantic_model.__name__}"

    # Create the model name
    model_name: str = pydantic_model.__name__

    # Track models currently being generated to avoid recursive loops
    in_progress_set: Optional[Set[Type[BaseModel]]] | None = None
    if model_registry is not None:
        # Use ModelRegistry for isolated tracking
        existing_model = model_registry.get_sqlalchemy_model(
            pydantic_model, for_generation=True
        )
        if existing_model:
            return existing_model

        in_progress_set = getattr(
            model_registry, "_sqlalchemy_models_in_progress", None
        )
        if in_progress_set is None:
            in_progress_set = set()
            setattr(model_registry, "_sqlalchemy_models_in_progress", in_progress_set)

        if pydantic_model in in_progress_set:
            existing = model_registry.db_models.get(pydantic_model)
            if existing is not None:
                return existing
        else:
            in_progress_set.add(pydantic_model)
    # Note: Global registry fallback removed - all models must use isolated ModelRegistry

    # Extract mixin classes from the Pydantic model
    mixin_classes = _extract_mixin_classes(pydantic_model)

    # Get existing columns from base classes to avoid conflicts
    existing_columns = _get_existing_columns(mixin_classes, base_model)

    # Start building the class dictionary. Declared indexes are built anew
    # for each table (see pydantic2.sqlalchemy.indexes).
    table_indexes = tuple(
        declared.build() for declared in getattr(pydantic_model, "table_indexes", ())
    )
    class_dict: Dict[str, Any] = {
        "__tablename__": tablename,
        "__table_args__": (*table_indexes, {"comment": table_comment}),
        "__module__": pydantic_model.__module__,
    }
    # Access inherited through references (StaticPermissions reads these
    # from the database class).
    for permission_attr in PERMISSION_CLASS_ATTRIBUTES:
        declared = getattr(pydantic_model, permission_attr, None)
        if declared:
            class_dict[permission_attr] = declared

    # Process fields from the Pydantic model
    for field_name, field_info in pydantic_model.model_fields.items():
        # Skip if column already exists in base classes
        if field_name in existing_columns:
            continue

        # Get the field type from the model annotation
        field_type = pydantic_model.model_fields[field_name].annotation

        # Create SQLAlchemy column from field
        column = _create_column_from_field(
            field_name, field_type, field_info, owner=pydantic_model.__name__  # type: ignore[arg-type]
        )
        if column is not None:
            class_dict[_sanitize_field_name(field_name)] = column

    reference_configs = _process_reference_fields(
        pydantic_model,
        class_dict,
        existing_columns,
        tablename,
        model_registry._bound_model_names,
    )

    try:
        model_class = type(model_name, (base_model, *mixin_classes), class_dict)

        _fix_null_type_columns(model_class)
        _ensure_reference_foreign_keys(model_class, reference_configs)

        model_registry.db_models[pydantic_model] = model_class
        logger.debug(f"Registered {model_name} in isolated ModelRegistry")

        model_class.dto = pydantic_model  # type: ignore[attr-defined]

        return model_class
    finally:
        if model_registry is not None and in_progress_set is not None:
            in_progress_set.discard(pydantic_model)


def _fix_null_type_columns(model_class: Type[Any]) -> None:
    """
    Fix any columns in the model that have NullType by replacing with appropriate types.

    This is needed because declared_attr properties from mixins might return NullType()
    when DatabaseManager isn't properly initialized.
    """
    if not hasattr(model_class, "__table__"):
        return

    from sqlalchemy.sql.sqltypes import NullType

    # Check each column in the table
    for column in model_class.__table__.columns:
        if isinstance(column.type, NullType):
            # Replace NullType with appropriate type based on column name
            if is_reference_field_name(column.name) or column.name == PRIMARY_KEY_FIELD:
                # ID fields should be String (UUID)
                column.type = String()
            elif column.name.endswith("_at"):
                # Timestamp fields should be DateTime
                from sqlalchemy import DateTime

                column.type = DateTime()
            else:
                # Default to String for unknown fields
                column.type = String()


def _ensure_reference_foreign_keys(
    model_class: Type[Any], reference_configs: List[Dict[str, Any]]
) -> None:
    if not reference_configs or not hasattr(model_class, "__table__"):
        return

    table = getattr(model_class, "__table__", None)
    if table is None:
        return

    for config in reference_configs:
        column_name = config["column_name"]
        column = table.columns.get(column_name)
        if column is None:
            logger.debug(
                "Reference column {} missing on {} during FK enforcement",
                column_name,
                model_class.__name__,
            )
            continue

        ref_table_name = config.get("ref_table_name")
        if ref_table_name and not column.foreign_keys:
            fk = ForeignKey(f"{ref_table_name}.id")
            column.append_foreign_key(fk)
            if fk.constraint is None:
                constraint = ForeignKeyConstraint(
                    [table.c[column_name]],
                    [f"{ref_table_name}.id"],
                    name=fit_identifier(
                        f"fk_{table.name}_{column_name}_{ref_table_name}"
                    ),
                )
                table.append_constraint(constraint)
            column.nullable = config["is_optional"]
            fk_comment_prefix = (
                "Optional foreign key" if config["is_optional"] else "Foreign key"
            )
            column.comment = (
                column.comment
                or f"{fk_comment_prefix} to {config['entity_comment_name']}"
            )


def _analyze_model_dependencies(bll_models: Dict[str, Type[BaseModel]]) -> List[str]:
    """
    Analyze dependencies between BLL models to determine creation order.

    Args:
        bll_models: Dictionary of BLL models

    Returns:
        List of model names in dependency order (dependencies first)
    """
    dependencies: Dict[str, Set[str]] = {}

    for model_name, pydantic_model in bll_models.items():
        if (
            model_name.endswith("ReferenceModel")
            or model_name.endswith("NetworkModel")
            or "." in model_name
        ):
            continue

        deps: Set[str] = set()

        # Check for Reference.ID dependencies
        if hasattr(pydantic_model, "Reference") and hasattr(
            pydantic_model.Reference, "ID"
        ):
            ref_class = pydantic_model.Reference.ID
            ref_fields = get_type_hints(ref_class)

            for name, field_type in ref_fields.items():
                if is_reference_field_name(name):
                    entity_name = reference_relationship_name(name)
                    entity_class_name = Naming.pascalcase(entity_name)

                    # Look for the referenced model
                    ref_model_name = reference_target_model_name(name)
                    if ref_model_name in bll_models and ref_model_name != model_name:
                        deps.add(ref_model_name)

        dependencies[model_name] = deps

    # Topological sort to get creation order
    ordered: List[str] = []
    visited: Set[str] = set()
    temp_visited: Set[str] = set()

    def visit(model_name):
        if model_name in temp_visited:
            # Circular dependency - skip this dependency
            return
        if model_name in visited:
            return

        temp_visited.add(model_name)

        # Visit dependencies first
        for dep in dependencies.get(model_name, set()):
            if dep in dependencies:  # Only visit if it's in our model list
                visit(dep)

        temp_visited.remove(model_name)
        visited.add(model_name)
        ordered.append(model_name)

    # Visit all models
    for model_name in dependencies:
        if model_name not in visited:
            visit(model_name)

    return ordered


def get_scaffolded_model(model_name: str) -> Optional[Type[Any]]:
    """
    Get a scaffolded SQLAlchemy model by name.

    Note: Global registry removed - this function is deprecated.
    Use the ModelRegistry from app state instead.

    Args:
        model_name: Name of the model

    Returns:
        None (function deprecated)
    """
    logger.warning(
        "get_scaffolded_model is deprecated - use ModelRegistry from app state"
    )
    return None


def list_scaffolded_models() -> List[str]:
    """
    List all scaffolded SQLAlchemy model names.

    Note: Global registry removed - this function is deprecated.
    Use the ModelRegistry from app state instead.

    Returns:
        Empty list (function deprecated)
    """
    logger.warning(
        "list_scaffolded_models is deprecated - use ModelRegistry from app state"
    )
    return []

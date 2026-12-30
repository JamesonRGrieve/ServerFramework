# SPDX-License-Identifier: AGPL-3.0-or-later
import contextvars
import inspect
import re
import threading
import time
import weakref
from collections import OrderedDict
from contextlib import contextmanager
from enum import Enum as PyEnum  # Import Python Enum
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Type,
    TypeVar,
    Union,
)

from zephyrex.lib import Naming
from sqlalchemy import (  # Import inspect and Integer
    Integer,
    and_,
    bindparam,
    event,
    exists,
    false,
    func,
    literal,
    not_,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.expression import CTE, BindParameter

# REMOVED: from database.DB_Auth import Permission, Role, Team, UserTeam # Assuming these are the correct locations
from zephyrex.database.HookRegistries import _acl_hooks, _invitation_hooks
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

# Type variable for generic models
T = TypeVar("T")

# Define system IDs with different permission levels
ROOT_ID = env("ROOT_ID")
SYSTEM_ID = env("SYSTEM_ID")
TEMPLATE_ID = env("TEMPLATE_ID")

# The accounts table, whose read rule is its own (see the users rule in
# generate_permission_filter).
USERS_TABLE = "users"

# The roles table, whose rule is its own too (_role_filter): a team's roles
# answer only to that team's live members.
ROLES_TABLE = "roles"

# Team memberships answer to their team alone: its live members see them and
# its admins manage them, whoever wrote the row. The server writes them as
# ROOT (team creation, invitation acceptance), so ROOT's authorship must not
# hide them; and no SYSTEM-written one is shown to everyone.
MEMBERSHIPS_TABLE = "user_teams"
# The auth_invitations tables, named here for their permission rules.
INVITEES_TABLE = "invitees"

# The explicit noes (acl_rbac): who may not reach a record, whatever grants
# it. Closed to everyone but the server; AccessDenialManager serves them to
# those who may share the record.
DENIALS_TABLE = "access_denials"

# Tables whose records cannot be denied: each has a closed rule of its own.
UNDENIABLE_TABLES = frozenset(
    {
        USERS_TABLE,
        ROLES_TABLE,
        MEMBERSHIPS_TABLE,
        INVITEES_TABLE,
        DENIALS_TABLE,
        "teams",
        "invitations",
        "permissions",
    }
)


def _active(model: Any) -> Any:
    """The predicate for a permission, membership or invitation row that
    still grants access: not expired (no expiry, or one still ahead) and
    not deleted. Encoded once because it is security-critical.

    The deletion half matters because these rows are read through core
    ``select()`` subqueries, which the ORM's automatic ``deleted_at IS NULL``
    filter does not reach: a revoked grant or a removed team membership
    would otherwise go on granting access.
    """
    not_expired = or_(model.expires_at.is_(None), model.expires_at > func.now())
    if hasattr(model, "deleted_at"):
        return and_(not_expired, model.deleted_at.is_(None))
    return not_expired


def is_any_internal_id(user_id: str) -> bool:
    """Check if the user ID is any of the system IDs."""
    return user_id in (ROOT_ID, SYSTEM_ID, TEMPLATE_ID)


def is_root_id(user_id: str) -> bool:
    """Check if the user ID is the ROOT_ID."""
    return user_id == ROOT_ID


def is_system_id(user_id: str) -> bool:
    """Check if the user ID is the SYSTEM_ID."""
    return user_id == SYSTEM_ID


def is_server_id(user_id: str) -> bool:
    """Whether the user ID is the server's own: ROOT or SYSTEM (not
    TEMPLATE, which owns template rows but acts for no one)."""
    return user_id in (ROOT_ID, SYSTEM_ID)


def is_system_user_id(user_id: str) -> bool:
    """Alias of :func:`is_system_id`. Some callers prefer the
    `_user_` form; both names resolve to the same SYSTEM_ID check so
    that authorization helpers do not fork on naming."""
    return user_id == SYSTEM_ID


def referenced_class(db_cls: Any, ref_name: str) -> Optional[Any]:
    """The mapped class ``db_cls`` references as ``ref_name``, found through
    its relationship of that name, else the foreign key on its
    ``<ref_name>_id`` column, else the table the reference names by the
    builder's convention (``conversation`` → ``conversations``): models
    built from Pydantic declare references as ``_id`` columns, often with
    neither a relationship nor a constraint. None when the class has no such
    column or no table answers to it."""
    ref_attr = getattr(db_cls, ref_name, None)
    if (
        ref_attr is not None
        and hasattr(ref_attr, "property")
        and hasattr(ref_attr.property, "mapper")
    ):
        return ref_attr.property.mapper.class_
    table = getattr(db_cls, "__table__", None)
    column = table.c.get(f"{ref_name}_id") if table is not None else None
    if column is None:
        return None
    if column.foreign_keys:
        target_name = next(iter(column.foreign_keys)).column.table.name
    else:
        from zephyrex.lib.AbstractPydantic2 import default_name_processor

        target_name = default_name_processor.generate_resource_name(
            Naming.pascalcase(ref_name), use_plural=True
        )
    for mapper in db_cls.registry.mappers:
        if mapper.local_table.name == target_name:
            return mapper.class_
    return None


class DanglingPermissionReference(RuntimeError):
    """A model's ``permission_references`` names a record it cannot reach."""


def dangling_permission_references(db_classes: Iterable[Any]) -> List[str]:
    """Each declared permission reference among ``db_classes`` that
    :func:`referenced_class` cannot resolve, described by model, reference
    and the column it needs. Every check through one is refused, so the
    registry refuses to build with any (``ModelRegistry.commit``)."""
    problems: List[str] = []
    for db_cls in db_classes:
        for ref_name in getattr(db_cls, "permission_references", None) or ():
            if referenced_class(db_cls, ref_name) is not None:
                continue
            column = f"{ref_name}_id"
            table = getattr(db_cls, "__table__", None)
            if table is None or table.c.get(column) is None:
                reason = f"its table has no {column} column"
            else:
                reason = f"its {column} column names no table in this app"
            problems.append(
                f"{db_cls.__name__} declares permission reference "
                f"'{ref_name}', but {reason}"
            )
    return problems


def declarative_base_of(db_cls: Any) -> Any:
    """The declarative base a mapped class was built on: what the
    permission checks resolve the auth tables (roles, teams) through."""
    for base in db_cls.__mro__:
        if "registry" in base.__dict__ and "__table__" not in base.__dict__:
            return base
    raise ValueError(f"{db_cls.__name__} is not a declaratively mapped class")


def is_template_id(user_id: str) -> bool:
    """Check if the user ID is the TEMPLATE_ID."""
    return user_id == TEMPLATE_ID


def inherits_access(db_cls: Any) -> bool:
    """Whether records of ``db_cls`` take their access only from the
    records they reference (its ``permission_references``) and from
    Permission rows. Such a record's own owner, team and creator columns
    grant nothing: a user who wrote a message keeps it only while they can
    see its conversation, and a row planted on someone else's parent is
    not its planter's."""
    return bool(getattr(db_cls, "permission_references", None))


def shared_when_system(db_cls: Any) -> bool:
    """Whether every user may view the rows of ``db_cls`` that SYSTEM
    wrote. Only a model that opts in (``shared_when_system = True``: the
    seeded catalogs, such as extensions, abilities and providers) shares
    them; any other row SYSTEM writes (a provisioned team, a roll-up, a row
    created with the SYSTEM API key) is seen by its owner, team and grants
    like any row."""
    return bool(getattr(db_cls, "shared_when_system", False))


def team_id_names_audience(db_cls: Any) -> bool:
    """Whether a row's ``team_id`` names who it is for (a grant's grantee)
    rather than the team it belongs to. Such a model declares it
    (``team_id_names_audience = True``) and keeps a create rule of its own
    (``create_validation``; ``TeamAudience_test`` holds every one to it):
    the membership rule of ``may_name_team`` does not apply to it."""
    return bool(getattr(db_cls, "team_id_names_audience", False))


def may_name_team(user_id: str, db_cls: Any, team_id: Any, db: Session) -> bool:
    """Whether ``user_id`` may write a row of ``db_cls`` that names
    ``team_id`` (a create, or an update that sets or changes it): only with
    a live membership of exactly that team (enabled, unexpired, undeleted,
    the team live), not of its sub-team or parent team. ROOT and SYSTEM may
    name any team; a row with no team, a table without ``team_id`` and a
    model whose ``team_id`` names an audience are not held to it."""
    if team_id is None or is_server_id(user_id):
        return True
    if not hasattr(db_cls, "team_id") or team_id_names_audience(db_cls):
        return True
    return bool(
        db.query(
            _live_membership_in(str(team_id), user_id, declarative_base_of(db_cls))
        ).scalar()
    )


def server_row_modifiable_by(user_id: str, created_by_user_id: Optional[str]) -> bool:
    """Whether ``user_id`` may change a row ``created_by_user_id`` wrote,
    as far as its author goes: what ROOT wrote is ROOT's, and what SYSTEM
    or the template account wrote is ROOT's and SYSTEM's. Anyone may
    change what a user wrote, given access."""
    if created_by_user_id == ROOT_ID:
        return is_root_id(user_id)
    if created_by_user_id in (SYSTEM_ID, TEMPLATE_ID):
        return is_server_id(user_id)
    return True


def gen_not_found_msg(classname):
    """Generate a standard 'not found' message for a given class.

    Delegates to the canonical implementation in
    :mod:`zephyrex.logic.AbstractLogicManager.models` so the message format
    lives in exactly one place. The import is deferred to call time to avoid a
    circular import (``StaticPermissions`` is imported by the BLL layer during
    that package's own initialization).
    """
    from zephyrex.logic.AbstractLogicManager.models import (
        gen_not_found_msg as _canonical_gen_not_found_msg,
    )

    return _canonical_gen_not_found_msg(classname)


# Column names by table: every read validates its keyword filters against
# them, and a mapped table's columns do not change once it is built.
_table_column_names: "weakref.WeakKeyDictionary[Any, frozenset[str]]" = (
    weakref.WeakKeyDictionary()
)


def _column_names(table: Any) -> frozenset[str]:
    names = _table_column_names.get(table)
    if names is None:
        names = frozenset(column.name for column in table.columns)
        _table_column_names[table] = names
    return names


def validate_columns(cls, updated=None, **kwargs):
    """
    Validate that the provided column names exist in the model.

    Args:
        cls: The model class
        updated: Dictionary of fields to update
        **kwargs: Additional filter parameters

    Raises:
        ValueError: If invalid columns are provided
    """
    valid_columns = _column_names(cls.__table__)
    invalid_keys = [key for key in kwargs if key not in valid_columns]
    invalid_update = []  # Initialize here
    if updated:
        invalid_update = [key for key in updated if key not in valid_columns]
    if invalid_keys or (updated and invalid_update):
        raise ValueError(
            f"Invalid keys for {cls.__name__} in validation: {invalid_keys}"
            if not updated
            else f"Invalid keys for {cls.__name__} in validation: (keys, update) {invalid_keys, invalid_update}"
        )


def get_referenced_records(record, visited=None):
    """
    Follow all permission_references chains to find the records that hold the actual permissions.
    (Still needed for hybrid permission reference checks if full SQL is too complex, and for create checks)

    Args:
        record: The record to start from
        visited: Set of already visited records to prevent infinite recursion

    Returns:
        list: All records that hold actual permissions (with user_id and team_id)
    """
    if visited is None:
        visited = set()
        result = [record]  # Always include the starting record in the results
    else:
        result = [record]  # Include this record in all recursive calls as well

    # Create a unique identifier for the record to prevent infinite recursion
    # Using class name and id for the identifier
    record_class_name = type(record).__name__
    record_id = getattr(record, "id", None)
    record_identifier = (record_class_name, record_id)

    # If we've already visited this record, we have a circular reference
    if record_identifier in visited:
        raise ValueError(
            f"Circular permission reference detected for {record_identifier}"
        )

    # Add this record to the visited set - must be before recursion to detect cycles
    visited.add(record_identifier)

    # Check for both permission_references (plural) and permission_reference (singular)
    has_plural_refs = (
        hasattr(record, "permission_references") and record.permission_references
    )
    has_singular_ref = (
        hasattr(record, "permission_reference") and record.permission_reference
    )

    # If record doesn't have any permission references, this is a leaf record
    if not has_plural_refs and not has_singular_ref:
        return result

    referenced_records = []

    # Follow each reference in permission_references (plural)
    if has_plural_refs:
        for ref_name in record.permission_references:
            # Get the reference attribute (relationship)
            ref_attr = getattr(record, ref_name, None)

            # Only follow this reference if it's populated
            if ref_attr is not None:
                try:
                    # Create a new visited set that includes all previously visited records
                    # This ensures circular references are detected across different branches
                    new_visited = visited.copy()
                    referenced_records.extend(
                        get_referenced_records(ref_attr, new_visited)
                    )
                except ValueError as e:
                    # Re-raise the error to propagate circular reference detection upward
                    raise ValueError(
                        f"Circular reference detected via {ref_name}: {str(e)}"
                    )

    # Follow permission_reference (singular) for backward compatibility
    elif has_singular_ref:
        ref_name = record.permission_reference
        ref_attr = getattr(record, ref_name, None)

        if ref_attr is not None:
            try:
                # Create a new visited set that includes all previously visited records
                new_visited = visited.copy()
                referenced_records.extend(get_referenced_records(ref_attr, new_visited))
            except ValueError as e:
                # Re-raise the error to propagate circular reference detection upward
                raise ValueError(
                    f"Circular reference detected via {ref_name}: {str(e)}"
                )

    # Combine results - note that we now include all records regardless of whether they're
    # at the start of the chain or in the middle
    result.extend(referenced_records)

    # Return all collected records
    return result


def find_create_permission_reference_chain(cls, db, visited=None):
    """
    Follow create_permission_reference chain to find the class that determines create permissions.
    (Still needed for create checks)

    Args:
        cls: The model class to start from
        db: Database session
        visited: Set of already visited classes to prevent infinite recursion

    Returns:
        tuple: (final_class, ref_attr_name) tuple with the class that determines permissions
               and the attribute name that references it
    """
    if visited is None:
        visited = set()

    # Prevent infinite recursion
    if cls in visited:
        raise ValueError(
            f"Circular create_permission_reference detected for {cls.__name__}"
        )

    visited.add(cls)

    # Determine the create_permission_reference to follow
    create_perm_ref = None

    # First check for explicit create_permission_reference
    if hasattr(cls, "create_permission_reference") and cls.create_permission_reference:
        create_perm_ref = cls.create_permission_reference
    # If not defined but has exactly one permission_reference, use that
    elif hasattr(cls, "permission_references") and len(cls.permission_references) == 1:
        create_perm_ref = cls.permission_references[0]
    # If multiple references and no create_permission_reference, raise error
    elif hasattr(cls, "permission_references") and len(cls.permission_references) > 1:
        # Log warning but continue to avoid breaking existing code
        logger.warning(
            f"Multiple permission references in {cls.__name__} but no create_permission_reference defined: {cls.permission_references}"
        )
        # We'll return this class as the final class since we can't determine which reference to follow
        return (cls, None)

    # If no create_permission_reference to follow, this class is the final one
    if not create_perm_ref:
        return (cls, None)

    # If the class has a create_permission_reference, follow it
    ref_name = create_perm_ref

    ref_model = referenced_class(cls, ref_name)
    if ref_model is not None:
        # Recursively follow the chain, creating a new copy of the visited set
        # This ensures proper detection of circular references across different branches
        new_visited = visited.copy()
        return find_create_permission_reference_chain(ref_model, db, new_visited)
    else:
        raise ValueError(
            f"Invalid relationship attribute '{ref_name}' in {cls.__name__}"
        )


def _is_permission_class(cls: Any) -> bool:
    """Whether ``cls`` is the Permission table's mapped class (acl_rbac's,
    through its hook), by identity, not by name: the checks below once
    keyed on ``cls.__name__ == "Permission"``, which a renamed generated
    class would have skipped without a sound."""
    hook = _acl_hooks["permission_db_class"]
    if hook is None or not isinstance(cls, type):
        return False
    # Only a class already mapped to the permissions table is asked about:
    # the hook builds the Permission class on the base it is given, which on
    # a base without that table (a minimal test registry) would map a class
    # with no table behind it.
    if getattr(cls, "__tablename__", None) != "permissions":
        return False
    try:
        permission_db_cls = hook(declarative_base_of(cls))
    except ValueError:  # not a mapped class
        return False
    return issubclass(cls, permission_db_cls)


def _permission_class(declarative_base: Any) -> Any:
    """The Permission table's mapped class, or None in an app that did not
    load ``acl_rbac``. The hook alone does not tell: it is the process's,
    while the table is the app's. An app beside one with the extension (two
    in one process) queried a ``permissions`` table it does not have."""
    hook = _acl_hooks["permission_db_class"]
    metadata = getattr(declarative_base, "metadata", None)
    if hook is None or metadata is None or "permissions" not in metadata.tables:
        return None
    return hook(declarative_base)


def granted_flags(kwargs: Dict[str, Any]) -> List["PermissionType"]:
    """The permission levels a Permission's fields set (``can_view`` ...)."""
    return [level for level in PermissionType if kwargs.get(level.value)]


def _mapped_class_for_table(declarative_base: Any, table_name: str) -> Any:
    """The class ``declarative_base``'s registry maps to ``table_name``, or
    None."""
    for mapper in declarative_base.registry.mappers:
        mapped = mapper.class_
        if getattr(mapped, "__tablename__", None) == table_name:
            return mapped
    return None


def check_permission_table_access(user_id, cls, db, operation=None, **kwargs):
    """
    Special permission check for the Permission table.
    Users need SHARE permission or admin access to the resource they're trying to manage permissions for.

    Args:
        user_id: The ID of the user to check
        cls: The model class being checked (should be Permission)
        db: Database session
        operation: The operation being performed (create, update, delete)
        **kwargs: Permission properties, including resource_type and resource_id

    Returns:
        tuple: (True/False, error_message) indicating if access is granted and why not if denied
    """
    # If not dealing with a Permission record, don't do special checks
    if not _is_permission_class(cls):
        return (True, None)

    # For Permission entities, ensure user can manage permissions on the target resource
    resource_type = kwargs.get("resource_type")
    resource_id = kwargs.get("resource_id")

    if not resource_type or not resource_id:
        return (False, "Missing resource_type or resource_id for permission assignment")

    # Special handling for system users
    if is_root_id(user_id):
        return (True, None)  # ROOT_ID can manage all permissions

    if is_system_id(user_id):
        return (True, None)  # SYSTEM_ID can also manage all permissions

    # Check if the user can manage permissions for this resource, and holds
    # every flag the grant carries
    return can_manage_permissions(
        user_id,
        resource_type,
        resource_id,
        db,
        operation,
        flags=granted_flags(kwargs),
        declarative_base=declarative_base_of(cls),
    )


def check_access_to_all_referenced_entities(
    user_id, cls, db, minimum_role=None, **kwargs
):
    """
    Check if the user has access to all referenced entities specified by foreign keys.
    (Still needed for create checks, uses optimized permission checks internally)

    Args:
        user_id: The ID of the user to check
        cls: The model class
        db: Database session
        minimum_role: Minimum role name required
        **kwargs: Foreign key values to check

    Returns:
        tuple: (True/False, missing_entity_info) tuple indicating if access is granted
               and which entity is missing if access is denied
    """
    # Special handling for Permission table
    if _is_permission_class(cls):
        can_access, error_msg = check_permission_table_access(
            user_id, cls, db, **kwargs
        )
        if not can_access:
            return (
                False,
                ("Permission", "resource", kwargs.get("resource_id"), error_msg),
            )

    # Get all the foreign key relationships
    # Check if permission_references attribute exists and is not empty/None
    permission_refs = getattr(cls, "permission_references", None)
    if not permission_refs:
        return (True, None)

    # Check each reference from permission_references
    for ref_name in permission_refs:
        ref_id_field = f"{ref_name}_id"

        # SECURITY FIX: Missing reference IDs are treated as permission denials
        # This prevents skipping permission checks for entities referenced through foreign keys
        if ref_id_field not in kwargs or kwargs[ref_id_field] is None:
            logger.warning(
                f"Missing required reference '{ref_id_field}' for {cls.__name__}, denying access"
            )
            return (
                False,
                (cls.__name__, ref_id_field, None, "missing_required_reference"),
            )

        ref_model = referenced_class(cls, ref_name)
        if ref_model is None:
            # A declared reference that leads nowhere grants nothing.
            logger.warning(
                f"Invalid permission reference attribute '{ref_name}' in class '{cls.__name__}'"
            )
            return (False, (cls.__name__, ref_id_field, None, "invalid_reference"))

        # Get the referenced record
        ref_id = kwargs[ref_id_field]

        # Check if user has access to this record using the optimized check.
        # Defaulting to VIEW access unless minimum_role is specified. The role
        # goes to the ``minimum_role`` param, not the ``declarative_base`` slot.
        access_result, error_msg = check_permission(
            user_id,
            ref_model,
            ref_id,
            db,
            declarative_base=declarative_base_of(ref_model),
            minimum_role=minimum_role,
        )

        if access_result == PermissionResult.NOT_FOUND:
            return (False, (ref_model.__name__, ref_id_field, ref_id, "not_found"))
        elif access_result != PermissionResult.GRANTED:
            return (False, (ref_model.__name__, ref_id_field, ref_id, "no_access"))

    # If all checks pass, user has access to all referenced entities
    return (True, None)


# Cache of ``{__tablename__: SQLAlchemy model}`` maps keyed by the exact tuple of
# BLL module paths scanned. That tuple is a pure function of the loaded extension
# set, so a changed extension set yields a new key and rebuilds the map. Building
# the map is an O(modules x members) reflective import + ``inspect.getmembers``
# scan; memoizing turns the per-call scan into a dict lookup.
_resource_model_map_cache: dict[tuple[str, ...], dict[str, Any]] = {}


def _resource_type_model_map(bll_modules: tuple[str, ...]) -> dict[str, Any]:
    """Build (and cache) a ``{__tablename__: SQLAlchemy model}`` map for the given
    BLL modules.

    Reproduces the historical first-match scan exactly: modules are scanned in
    order and members in ``inspect.getmembers`` order, so the first model that
    claims a given table name wins (``setdefault``). Errors reading a candidate's
    ``.DB`` are swallowed and unimportable modules are skipped, matching the
    previous inline behavior.
    """
    cached = _resource_model_map_cache.get(bll_modules)
    if cached is not None:
        return cached

    import importlib

    from sqlalchemy.ext.declarative import DeclarativeMeta

    model_map: dict[str, Any] = {}
    for module_name in bll_modules:
        try:
            module = importlib.import_module(module_name)
        except (ImportError, ModuleNotFoundError) as e:
            logger.debug(
                f"Could not import BLL module {module_name} for permission check: {e}"
            )
            continue
        for name, obj in inspect.getmembers(module):
            # Check if it's a BLL model class with DatabaseMixin
            if (
                hasattr(obj, "__bases__")
                and any("DatabaseMixin" in str(base) for base in obj.__bases__)
                and hasattr(obj, "DB")
            ):
                try:
                    # Get the SQLAlchemy model from the .DB property
                    db_model = obj.DB
                    if isinstance(db_model, DeclarativeMeta) and hasattr(
                        db_model, "__tablename__"
                    ):
                        model_map.setdefault(db_model.__tablename__, db_model)
                except Exception as e:
                    logger.debug(f"Error accessing .DB property of {name}: {e}")
                    continue

    _resource_model_map_cache[bll_modules] = model_map
    return model_map


def can_manage_permissions(
    user_id,
    resource_type,
    resource_id,
    db,
    operation_type=None,
    flags: Sequence["PermissionType"] = (),
    declarative_base: Any = None,
    gate: Sequence["PermissionType"] = (),
):
    """
    Check if a user can manage permissions for a resource: SHARE on it, and
    every one of ``flags`` (the levels the grant being made or changed
    sets), so a grant carries only what its granter holds. EDIT alone once
    sufficed, and nothing capped the flags, so an EDIT holder could grant
    DELETE and SHARE (SF Identity's audit). ROOT and SYSTEM manage anything.

    ``gate`` names the levels any one of which opens the check in place of
    SHARE. Revoking a grant passes SHARE and DELETE: whoever may delete the
    record may remove it with every grant on it, so revoking one grant gives
    them nothing more (finding 17: a team admin could delete a team record
    but not revoke a grant on it).

    Args:
        user_id: The ID of the user to check
        resource_type: The table name (string) of the resource type to check
        resource_id: The ID of the resource to check
        db: Database session
        operation_type: Type of operation (create, edit, delete)

    Returns:
        tuple: (bool, error_message) indicating if user can manage permissions and why not if they can't
    """
    # Special handling for system users
    if is_root_id(user_id):
        return (True, None)  # ROOT_ID can manage all permissions

    if is_system_id(user_id):
        return (True, None)  # SYSTEM_ID can also manage all permissions

    # Validate resource_type to prevent injection
    if not isinstance(resource_type, str) or not resource_type.isalnum():
        # Allow underscores in table names but nothing else
        if isinstance(resource_type, str) and any(
            c != "_" for c in resource_type if not c.isalnum()
        ):
            return (False, f"Invalid resource type: {resource_type}")
        if not isinstance(resource_type, str):
            return (False, "Resource type must be a string")

    # Find the model class for this resource type. The set of BLL modules to scan
    # is a pure function of the loaded extension set (core modules plus one per
    # APP_EXTENSIONS entry), so the resolved table->model map is memoized on it.
    bll_modules = [
        "zephyrex.logic.BLL_Auth",
        "zephyrex.logic.BLL_Providers",
        "zephyrex.logic.BLL_Extensions",
    ]

    # Also check extension BLL modules if APP_EXTENSIONS is set
    app_extensions_str = env("APP_EXTENSIONS")
    if app_extensions_str:
        from zephyrex.app import parse_extension_csv

        extension_names = parse_extension_csv(app_extensions_str)
        for ext_name in extension_names:
            bll_modules.append(
                f"zephyrex.extensions.{ext_name}.BLL_{Naming.pascalcase(ext_name)}"
            )

    # The resource's mapped class, from the declarative registry the grant
    # lives in. The module scan below is the fallback for a caller with no
    # base; it reads ``obj.DB`` as a mapped class, which a model's ``DB`` (a
    # classmethod taking the base) never is, so on its own it found nothing
    # and every grant a user made was refused as an unknown resource type.
    model_class = (
        _mapped_class_for_table(declarative_base, resource_type)
        if declarative_base is not None
        else None
    ) or _resource_type_model_map(tuple(bll_modules)).get(resource_type)

    if not model_class:
        return (False, f"Could not find model class for resource type: {resource_type}")

    # System tables can only be managed by system users (already checked above)
    if hasattr(model_class, "system") and getattr(model_class, "system", False):
        return (False, f"Non-system users cannot manage permissions for system tables")

    # Check if the record exists and isn't deleted
    record = db.query(model_class).filter(model_class.id == resource_id).first()
    if not record:
        return (False, f"Resource {resource_type} with ID {resource_id} not found")

    # Check for deleted records
    if hasattr(record, "deleted_at") and record.deleted_at is not None:
        return (False, f"Cannot manage permissions for deleted records")

    # One of the gate's levels (SHARE unless the caller names others) on the
    # record, then each flag the grant sets. The PermissionType goes to
    # ``required_level``, not the ``declarative_base`` slot.
    base = declarative_base_of(model_class)

    def holds(level: "PermissionType") -> bool:
        result, _ = check_permission(
            user_id,
            model_class,
            resource_id,
            db,
            declarative_base=base,
            required_level=level,
        )
        return bool(result == PermissionResult.GRANTED)

    opening = tuple(gate) or (PermissionType.SHARE,)
    if not any(holds(level) for level in opening):
        names = " or ".join(level.name for level in opening)
        return (
            False,
            f"User {user_id} does not have {names} permission to manage "
            f"permissions for {resource_type} {resource_id}",
        )
    for level in flags:
        if not holds(level):
            return (
                False,
                f"User {user_id} cannot grant {level.value} on {resource_type} "
                f"{resource_id}: a grant carries only what its granter holds",
            )
    return (True, None)


def user_can_create_referenced_entity(cls, user_id, db, minimum_role=None, **kwargs):
    """
    Check if user can create an entity based on create_permission_reference.
    (Still needed for create checks, uses optimized permission checks internally)

    Args:
        cls: The model class
        user_id: The ID of the user requesting to create
        db: Database session
        minimum_role: Minimum role required
        **kwargs: Foreign key values and other parameters

    Returns:
        tuple: (True/False, error_message) indicating if the user can create and why not if they can't
    """
    # Special handling for system users
    if is_root_id(user_id):
        return (True, None)  # ROOT_ID can create anything

    # If no create_permission_reference, default to standard permission check
    create_perm_ref = None
    if hasattr(cls, "create_permission_reference") and cls.create_permission_reference:
        create_perm_ref = cls.create_permission_reference
    elif hasattr(cls, "permission_references") and cls.permission_references:
        # Auto-determine the create_permission_reference if not explicitly defined
        if len(cls.permission_references) == 1:
            # If only one reference, use it automatically
            create_perm_ref = cls.permission_references[0]
        elif len(cls.permission_references) > 1:
            # If multiple references but no create_permission_reference, raise error
            return (
                False,
                f"Multiple permission references found in {cls.__name__} but no create_permission_reference defined: {cls.permission_references}",
            )

    if not create_perm_ref:
        # No create_permission_reference and no permission_references
        return (True, None)

    # (The Permission table is checked in check_access_to_all_referenced_
    # entities, before this: it has no permission references, so a branch
    # for it here was never reached.)

    try:
        # Find the class that determines create permissions
        target_cls, _ = find_create_permission_reference_chain(cls, db)

        # If the target class is this class, no need for special checks
        if target_cls == cls:
            return (True, None)

        # Check if the user has sufficient permissions on the referenced entity
        ref_name = create_perm_ref
        ref_id_field = f"{ref_name}_id"

        # If the reference ID isn't provided, we can't check permissions
        if ref_id_field not in kwargs or kwargs[ref_id_field] is None:
            return (False, f"Missing required reference: {ref_id_field}")

        ref_id = kwargs[ref_id_field]

        # Get the referenced entity model
        ref_model = referenced_class(cls, ref_name)
        if ref_model is None:
            return (False, f"Invalid reference attribute: {ref_name}")

        # Check if the user has admin access to the referenced entity
        # Admin access (EDIT permission) is required to create entities that reference this entity
        if not user_can_edit(
            user_id,
            ref_model,
            ref_id,
            db,
            declarative_base=declarative_base_of(ref_model),
        ):
            return (
                False,
                f"User {user_id} does not have admin access to {ref_model.__name__} {ref_id}",
            )

        return (True, None)

    except Exception as e:
        return (False, f"Error checking create permissions: {str(e)}")


class PermissionType(PyEnum):  # Inherit from Python Enum
    """Enum representing the type of permission."""

    VIEW = "can_view"
    EXECUTE = "can_execute"
    COPY = "can_copy"
    EDIT = "can_edit"
    DELETE = "can_delete"
    SHARE = "can_share"

    @property
    def denial_field(self) -> str:
        """The flag of an ``access_denials`` row that denies this level."""
        return f"deny_{self.name.lower()}"


# The levels at which a server-written row stays the server's
# (server_row_modifiable_by), as the write paths hold it.
SERVER_ROW_MODIFYING_LEVELS = frozenset({PermissionType.EDIT, PermissionType.DELETE})


class PermissionResult(PyEnum):  # Inherit from Python Enum
    """Enum representing the result of a permission check."""

    GRANTED = "granted"
    DENIED = "denied"
    NOT_FOUND = "not_found"
    ERROR = "error"


def _is_there(db: Session, record_db_cls: Any, record_id: str, *where: Any) -> bool:
    """Whether the record is there and meets ``where``. Selected from its own
    table: a condition that is plainly false (a type nobody is granted)
    swallows the id beside it, and an EXISTS naming no table is an error to
    SQLite."""
    found = select(record_db_cls.id).where(record_db_cls.id == record_id, *where)
    return bool(db.query(found.exists()).scalar())


def _granted_by_filter(
    user_id: str,
    record_cls: Any,
    record_db_cls: Any,
    record_id: str,
    db: Session,
    declarative_base: Any,
    required_level: PermissionType,
    minimum_role: Optional[str],
) -> tuple[PermissionResult, Optional[str]]:
    """``check_permission``'s answer from ``generate_permission_filter``
    alone: granted when the record matches it."""
    permission_filter = generate_permission_filter(
        user_id, record_cls, db, declarative_base, required_level
    )
    if _is_there(db, record_db_cls, record_id, permission_filter):
        return (PermissionResult.GRANTED, None)
    return (
        PermissionResult.DENIED,
        f"User {user_id} does not have {minimum_role or required_level.name.lower()} access to {record_cls.__name__} {record_id}",
    )


def check_permission(
    user_id,
    record_cls,
    record_id,
    db,
    declarative_base,
    required_level=None,
    minimum_role=None,
    db_manager=None,
):
    """
    Check if a user has permission to access a record using DB-level filtering logic.
    Determines the required PermissionType based on minimum_role or uses the provided required_level.

    Args:
        user_id: The ID of the user requesting access
        record_cls: The model class
        record_id: The ID of the record to check
        db: Database session
        declarative_base: The declarative base to use for accessing SQLAlchemy models
        required_level: Specific PermissionType required (takes precedence over minimum_role)
        minimum_role: Minimum role required (e.g., 'user', 'admin', 'superadmin')

    Returns:
        tuple: (PermissionResult, error_message) indicating the result and any error message
    """
    try:
        # Validate inputs to prevent null dereference
        if user_id is None:
            return (
                PermissionResult.ERROR,
                "User ID cannot be null",
            )

        if record_cls is None:
            return (
                PermissionResult.ERROR,
                "Record class cannot be null",
            )

        if record_id is None:
            return (
                PermissionResult.ERROR,
                "Record ID cannot be null",
            )

        if db is None:
            return (
                PermissionResult.ERROR,
                "Database session cannot be null",
            )

        # Root user has access to everything
        if is_root_id(user_id):
            return (PermissionResult.GRANTED, None)

        # Determine required permission level from minimum_role if not explicitly provided
        if required_level is None:
            if minimum_role == "superadmin":
                required_level = PermissionType.SHARE
            elif minimum_role == "admin":
                required_level = PermissionType.EDIT
            else:  # Default to VIEW for None, 'user', or anything else
                required_level = PermissionType.VIEW

        # Get the SQLAlchemy model for the record class. Use the shared resolver
        # so an already-mapped ORM class is returned as-is and ``.DB(base)`` is
        # only invoked for Pydantic (DatabaseMixin) inputs. Calling
        # ``record_cls.DB(declarative_base)`` unconditionally raised when
        # ``record_cls`` was already an ORM/DeclarativeMeta model (issue #229).
        record_db_cls = _resolve_db_class(record_cls, declarative_base)

        # Fetch the record. A single round-trip is sufficient: a ``None`` result
        # means the record does not exist (NOT_FOUND), and the row is needed
        # immediately below for the deleted/system/ownership checks. (A prior
        # ``exists()`` probe here duplicated this lookup with no added signal.)
        record = db.query(record_db_cls).filter(record_db_cls.id == record_id).first()
        if not record:
            return (
                PermissionResult.NOT_FOUND,
                gen_not_found_msg(record_cls.__name__),
            )

        # Check if the record is deleted - only ROOT_ID can see deleted records
        if hasattr(record, "deleted_at") and record.deleted_at is not None:
            if not is_root_id(user_id):
                return (
                    PermissionResult.DENIED,
                    f"User {user_id} cannot access deleted record {record_cls.__name__} {record_id}",
                )

        # Check system flag - only ROOT_ID and SYSTEM_ID can access system tables
        if hasattr(record_cls, "system") and getattr(record_cls, "system", False):
            # For VIEW operations, allow all users to access system entities
            if required_level == PermissionType.VIEW:
                return (PermissionResult.GRANTED, None)
            # For all other operations, only allow system users
            if not is_server_id(user_id):
                return (
                    PermissionResult.DENIED,
                    f"User {user_id} cannot modify system table {record_cls.__name__}",
                )

        # A role answers only to its own rule (_role_filter): neither who
        # wrote it nor a Permission row on it grants anything. A denial
        # answers to nobody but the server.
        if record_db_cls.__tablename__ in (ROLES_TABLE, DENIALS_TABLE):
            return _granted_by_filter(
                user_id,
                record_cls,
                record_db_cls,
                record_id,
                db,
                declarative_base,
                required_level,
                minimum_role,
            )

        # A record that inherits its access answers only to its parents and
        # to Permission rows (both in the filter below). Who wrote it grants
        # nothing; it only keeps a row the server wrote the server's to change.
        if inherits_access(record_db_cls):
            if required_level in SERVER_ROW_MODIFYING_LEVELS and not (
                server_row_modifiable_by(
                    user_id, getattr(record, "created_by_user_id", None)
                )
            ):
                return (
                    PermissionResult.DENIED,
                    f"User {user_id} cannot modify {record_cls.__name__} {record_id}, which the server wrote",
                )
        # Check if the user is the creator of the record
        elif (
            hasattr(record, "created_by_user_id")
            and record.created_by_user_id == user_id
        ):
            return (PermissionResult.GRANTED, None)

        # A record ROOT wrote is ROOT's, except where the filter says
        # otherwise (generate_permission_filter): a membership, which the
        # server writes for the team, decided below as the filter decides
        # it; and a row whose user_id names the asker, written for them,
        # which they view (finding 4). Changing such a row stays ROOT's: the
        # server wrote it about them, not for them to rewrite.
        elif (
            hasattr(record, "created_by_user_id")
            and record.created_by_user_id == env("ROOT_ID")
            and not (
                record_db_cls.__tablename__ == MEMBERSHIPS_TABLE
                or (
                    required_level == PermissionType.VIEW
                    and str(getattr(record, "user_id", None) or "") == str(user_id)
                )
            )
        ):
            return (
                PermissionResult.DENIED,
                f"User {user_id} cannot access records created by ROOT_ID",
            )

        # From here on every grant yields to an explicit no. The three
        # early ones below ask for it; the filter at the end carries it. A
        # record its reader is denied to VIEW is answered as one that is
        # not there.
        def refused_by_denial() -> Optional[tuple[PermissionResult, str]]:
            def denied(level: PermissionType) -> bool:
                return record_denied(
                    user_id, record_db_cls, record_id, db, declarative_base, level
                )

            if denied(PermissionType.VIEW):
                return (
                    PermissionResult.NOT_FOUND,
                    gen_not_found_msg(record_cls.__name__),
                )
            if denied(required_level):
                return (
                    PermissionResult.DENIED,
                    f"User {user_id} is denied {required_level.name.lower()} access to {record_cls.__name__} {record_id}",
                )
            return None

        # A user record's visibility is the users rule in
        # generate_permission_filter, whoever created it. Each account is
        # stamped as its own creator, so the grants below made the SYSTEM
        # and template accounts readable to anyone, as they would any user
        # row recorded as SYSTEM's; the filter excludes users from them too.
        creator_grants_apply = record_db_cls.__tablename__ != USERS_TABLE and not (
            inherits_access(record_db_cls)
        )

        # Records SYSTEM created on a model that shares them
        # (shared_when_system): all users can view, only ROOT_ID and
        # SYSTEM_ID can modify. Elsewhere a SYSTEM row is judged like any.
        if (
            creator_grants_apply
            and shared_when_system(record_db_cls)
            and hasattr(record, "created_by_user_id")
            and record.created_by_user_id == env("SYSTEM_ID")
        ):
            # For view operations, allow access
            if required_level == PermissionType.VIEW:
                return refused_by_denial() or (PermissionResult.GRANTED, None)
            # For other operations, only ROOT_ID and SYSTEM_ID
            if not is_server_id(user_id):
                return (
                    PermissionResult.DENIED,
                    f"User {user_id} cannot modify records created by SYSTEM_ID",
                )
            return (PermissionResult.GRANTED, None)

        # Check for records created by TEMPLATE_ID
        if (
            creator_grants_apply
            and hasattr(record, "created_by_user_id")
            and record.created_by_user_id == env("TEMPLATE_ID")
        ):
            # For view/copy/execute/share operations, all users can access
            if required_level in [
                PermissionType.VIEW,
                PermissionType.COPY,
                PermissionType.EXECUTE,
                PermissionType.SHARE,
            ]:
                return refused_by_denial() or (PermissionResult.GRANTED, None)
            # For edit/delete, only ROOT_ID and SYSTEM_ID can modify
            if not is_server_id(user_id):
                return (
                    PermissionResult.DENIED,
                    f"User {user_id} cannot modify records created by TEMPLATE_ID",
                )
            return (PermissionResult.GRANTED, None)

        # Now check for direct permissions in the Permission table.
        # The permission row is owned by the ``acl_rbac`` extension; without
        # it loaded, only the creator-only / team-membership paths above
        # grant access. Skipping this block is a fail-closed default:
        # absent the extension, a user without team admin rights never
        # sees a record they did not create.
        permission_db_cls = _permission_class(declarative_base)
        if permission_db_cls is not None:
            direct_permission = (
                db.query(permission_db_cls)
                .filter(
                    and_(
                        permission_db_cls.resource_type == record_db_cls.__tablename__,
                        permission_db_cls.resource_id == record_id,
                        permission_db_cls.user_id == user_id,
                        _active(permission_db_cls),
                        getattr(permission_db_cls, required_level.value) == True,
                    )
                )
                .first()
            )
            if direct_permission is not None:
                return refused_by_denial() or (PermissionResult.GRANTED, None)

        # If no direct permission, the permission filter decides.
        answer = _granted_by_filter(
            user_id,
            record_cls,
            record_db_cls,
            record_id,
            db,
            declarative_base,
            required_level,
            minimum_role,
        )
        if answer[0] == PermissionResult.GRANTED:
            return answer
        return refused_by_denial() or answer

    except Exception as e:
        logger.error(
            f"Error checking permission for {record_cls.__name__} {record_id}: {str(e)}"
        )
        return (PermissionResult.ERROR, str(e))


def _live_team(team_db_cls: Any, team_id_column: Any) -> Any:
    """Whether ``team_id_column`` names a team that exists and is not
    deleted: a lookup of that one team by its primary key.

    Not ``team_id IN (SELECT id FROM teams WHERE deleted_at IS NULL)``:
    SQLite builds that whole list of live teams for every use, and the
    filters used it four or five times a statement, a cost that grew with
    every team in the database rather than the requester's (17 ms a
    statement at 10k teams, sf-lat-02). Aliased, so it never correlates to
    a teams table the enclosing query reads.

    ``team_id_column`` must belong to the SELECT directly around this
    EXISTS: SQLAlchemy correlates only to that one, so a column from further
    out drags its table into the EXISTS's own FROM and the check passes for
    any live team."""
    live = aliased(team_db_cls)
    return exists().where(and_(live.id == team_id_column, live.deleted_at.is_(None)))


def _invited_team_ids(user_id: str, declarative_base: Any) -> Any:
    """The live teams a user holds a live, undeclined invitation to: by the
    invitation naming them (``invitations.user_id``) or by an invitee row
    naming them. Only the teams themselves, never their parents: a pending
    invitation lets its invitee read the invited team's row, to answer it,
    and nothing else of the team (finding 6).

    None where the app did not load ``auth_invitations`` (no such tables):
    the hooks are registered whenever the extension's module is imported,
    so each also answers None for an app without it."""
    from zephyrex.logic.BLL_Auth import TeamModel

    invitation_db_class_hook = _invitation_hooks["invitation_db_class"]
    invitee_db_class_hook = _invitation_hooks["invitee_db_class"]
    invitation_db_cls = (
        invitation_db_class_hook(declarative_base)
        if invitation_db_class_hook is not None
        else None
    )
    invitee_db_cls = (
        invitee_db_class_hook(declarative_base)
        if invitation_db_cls is not None and invitee_db_class_hook is not None
        else None
    )
    if invitation_db_cls is None or invitee_db_cls is None:
        return None
    team_db_cls = TeamModel.DB(declarative_base)
    invitation_filters = [
        invitation_db_cls.team_id.isnot(None),
        _live_team(team_db_cls, invitation_db_cls.team_id),
    ]
    if hasattr(invitation_db_cls, "deleted_at"):
        invitation_filters.append(invitation_db_cls.deleted_at.is_(None))
    if hasattr(invitation_db_cls, "expires_at"):
        invitation_filters.append(_active(invitation_db_cls))

    direct = select(invitation_db_cls.team_id.label("id")).where(
        invitation_db_cls.user_id == user_id, *invitation_filters
    )
    by_invitee = (
        select(invitation_db_cls.team_id.label("id"))
        .select_from(invitation_db_cls)
        .join(invitee_db_cls, invitee_db_cls.invitation_id == invitation_db_cls.id)
        .where(
            invitee_db_cls.user_id == user_id,
            invitee_db_cls.declined_at.is_(None),
            *invitation_filters,
        )
    )
    if hasattr(invitee_db_cls, "deleted_at"):
        by_invitee = by_invitee.where(invitee_db_cls.deleted_at.is_(None))
    return union_all(direct, by_invitee)


def _get_admin_accessible_team_ids_cte(
    user_id: Union[str, BindParameter[Any]],
    db: Optional[Session],
    declarative_base,
    max_depth: int = 5,
) -> CTE:
    """
    Generates a recursive CTE to find all team IDs accessible by a user:
    the teams they are a live member of, and those teams' parents.

    Args:
        user_id: The ID of the user, or a bound parameter that names it
        db: Database session (the CTE is built without one; may be None)
        declarative_base: The declarative base to use for accessing SQLAlchemy models
        max_depth: Maximum depth for recursion (default: 5)

    Only a live, enabled membership counts. A pending invitation is not a
    membership (finding 6): the invited team's own row is granted to its
    invitee by the teams rule (``_invited_team_ids``), and nothing else of
    the team through this set.

    A deleted team grants nothing: no membership in one counts, and the walk
    to parents stops at a deleted one, so its members lose its records with
    it.

    Returns:
        CTE: Common table expression with accessible team IDs
    """
    # Local import to break cycle
    from zephyrex.database.DatabaseManager import DatabaseManager
    from zephyrex.logic.BLL_Auth import (
        RoleModel,
        TeamModel,
        UserModel,
        UserTeamModel,
    )

    # Get SQLAlchemy models using the declarative base
    UserModel.DB(declarative_base)
    RoleModel.DB(declarative_base)
    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)

    combined_base = (
        select(
            user_team_db_cls.team_id.label("id"),
            user_team_db_cls.role_id.label("role_id"),
            func.cast(1, Integer).label("depth"),  # type: ignore[arg-type]
        )
        .where(user_team_db_cls.user_id == user_id)
        .where(user_team_db_cls.enabled == True)
        .where(_active(user_team_db_cls))
        .where(_live_team(team_db_cls, user_team_db_cls.team_id))
    )

    recursive_cte = combined_base.cte(recursive=True)

    # Every CTE and alias here is anonymous: SQLAlchemy numbers them per
    # statement (anon_1, anon_2...), so filters nested through permission
    # references never collide, and the same query compiles to the same SQL
    # each time (one statement-cache entry, one plan) instead of carrying a
    # random name.
    cte_alias = aliased(recursive_cte)
    team_alias = aliased(team_db_cls)

    recursive_term = (
        select(
            team_alias.parent_id.label("id"),
            cte_alias.c.role_id,
            cte_alias.c.depth + 1,
        )
        .select_from(team_alias)
        .join(cte_alias, team_alias.id == cte_alias.c.id)
        .where(team_alias.parent_id.isnot(None))
        .where(cte_alias.c.depth < max_depth)
    )
    recursive_term = recursive_term.where(_live_team(team_db_cls, team_alias.parent_id))

    recursive_cte = recursive_cte.union(recursive_term)

    return recursive_cte


def _live_sub_team_ids_cte(
    user_id: Union[str, BindParameter[Any]], declarative_base: Any
) -> CTE:
    """A recursive CTE of the teams at or below the user's live memberships:
    each team the user holds an enabled, unexpired, undeleted membership in
    (when that team is not deleted), and every sub-team beneath one at any
    depth. A deleted team ends the walk down through it, so its sub-teams
    are reached only through another live path.

    Only the ``id`` column is carried and the recursion is a ``UNION``, so a
    team already reached is not revisited: the walk ends on any hierarchy,
    a cyclic one included, without a depth bound."""
    from zephyrex.logic.BLL_Auth import TeamModel, UserTeamModel

    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)

    memberships = (
        select(user_team_db_cls.team_id.label("id"))
        .where(user_team_db_cls.user_id == user_id)
        .where(user_team_db_cls.enabled == True)
        .where(_active(user_team_db_cls))
        .where(_live_team(team_db_cls, user_team_db_cls.team_id))
    )
    sub_teams = memberships.cte(recursive=True)

    reached = aliased(sub_teams)
    child = aliased(team_db_cls)
    return sub_teams.union(
        select(child.id.label("id"))
        .select_from(child)
        .join(reached, child.parent_id == reached.c.id)
        .where(child.deleted_at.is_(None))
    )


# ----- The requester's team reach, resolved once per request ---------------
#
# Every permission filter carries the recursive team walks above, so a
# request that reads 30 times walked the hierarchy 30 times (rpg-ai,
# 2026-12-16: 30 of 41 statements of one chat prompt, 147 ms each under
# load). Inside a request (``team_reach_scope``, opened by
# ``TeamReachMiddleware`` and around each ability call) the two walks run
# once, as one statement, and every filter names the ids it found as a
# literal IN list. Outside one (a job, the CLI, a test) the filters keep
# the walks.
#
# A resolved reach is dropped when anything writes ``teams``,
# ``access_denials`` or ``user_teams`` (and again when that write commits, so
# a reader on another session sees it), when it is TEAM_REACH_TTL_SECONDS
# old, and when its request ends: a task the request started (a streamed reply)
# outlives it and walks the hierarchy again rather than keep a reach no
# write can correct.
TEAM_REACH_TTL_SECONDS = 5.0
_REACH_TABLES = ("teams", DENIALS_TABLE, MEMBERSHIPS_TABLE)
_REACH_WRITE = re.compile(
    r'^\s*(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:[`"]?\w+[`"]?\.)?[`"]?('
    + "|".join(_REACH_TABLES)
    + r')[`"]?(?:\s|\(|$)',
    re.IGNORECASE,
)


class _ReachMemo:
    """One request's resolved reaches, by declarative base and requester."""

    def __init__(self) -> None:
        self.open = True
        self.wrote = False
        self.reaches: Dict[tuple, tuple] = {}

    def forget(self) -> None:
        self.reaches = {}


_reach_memo: contextvars.ContextVar[Optional[_ReachMemo]] = contextvars.ContextVar(
    "zephyrex_team_reach", default=None
)
_reach_listening = False
_reach_listen_lock = threading.Lock()


# Whom each database's explicit noes name, and when it was asked. A write to
# them by this process replaces the lot (a primary and its replicas are engines
# of their own) just before it commits: a request asking in between can still
# keep the old answer for DENIALS_SEEN_TTL_SECONDS.
DENIALS_SEEN_TTL_SECONDS = 1.0
MAX_DENIED_SUBJECTS = 5000
_denials_seen: (
    "weakref.WeakKeyDictionary[Engine, tuple[float, Optional[frozenset]]]"
) = weakref.WeakKeyDictionary()
_WROTE_DENIALS = "zephyrex_wrote_denials"


def _reach_on_execute(conn, cursor, statement, parameters, context, executemany):
    written = _REACH_WRITE.match(statement)
    if written is None:
        return
    if written.group(1).lower() == DENIALS_TABLE:
        conn.info[_WROTE_DENIALS] = True
    memo = _reach_memo.get()
    if memo is not None:
        memo.forget()
        memo.wrote = True


def _reach_on_commit(conn) -> None:
    global _denials_seen
    if conn.info.pop(_WROTE_DENIALS, False):
        _denials_seen = weakref.WeakKeyDictionary()
    memo = _reach_memo.get()
    if memo is not None and memo.wrote:
        memo.forget()
        memo.wrote = False


def _reach_listen() -> None:
    """Watch every engine for team and membership writes, once per process."""
    global _reach_listening
    if _reach_listening:
        return
    with _reach_listen_lock:
        if not _reach_listening:
            event.listen(Engine, "after_cursor_execute", _reach_on_execute)
            event.listen(Engine, "commit", _reach_on_commit)
            _reach_listening = True


@contextmanager
def team_reach_scope() -> Iterator[None]:
    """Resolve each requester's team reach once in this context (one
    request, one ability call, one long task). A scope inside an open one
    shares its reaches. A task a request spawned inherits the request's
    scope, closed once the request ends; opened in the task, this scope is
    the task's own (rpg-ai's turn body, which reads long after its 204)."""
    outer = _reach_memo.get()
    if outer is not None and outer.open:
        yield
        return
    _reach_listen()
    memo = _ReachMemo()
    token = _reach_memo.set(memo)
    try:
        yield
    finally:
        memo.open = False
        memo.forget()
        _reach_memo.reset(token)


class TeamReachMiddleware:
    """ASGI middleware: one :func:`team_reach_scope` per HTTP request."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        with team_reach_scope():
            await self.app(scope, receive, send)


class _TeamReach:
    """The teams a requester reaches through live memberships: ``up``, each
    team they belong to and its live parents (up to 5 levels), and
    ``down``, each team they belong to and its live sub-teams. Either a
    pair of literal id tuples resolved in this request, or (``ids`` None)
    the recursive walks themselves. ``denials``, resolved with the pair, are
    the explicit noes naming the requester (``_denials_naming``); None where
    each statement reads them."""

    def __init__(
        self,
        user_id: str,
        declarative_base: Any,
        ids: Optional[tuple] = None,
        denials: Optional[tuple] = None,
    ) -> None:
        self.user_id = user_id
        self.declarative_base = declarative_base
        self.ids = ids
        self.denials = denials
        # Each walk is built once and shared by every use in a filter, so
        # the statement carries it once (one WITH), as before.
        self._parents: Optional[CTE] = None
        self._sub_teams: Optional[CTE] = None

    @property
    def key(self) -> Optional[tuple]:
        if self.ids is None:
            return None
        return (*self.ids, self.denials)

    def up(self, column: Any) -> Any:
        """``column`` names a team the requester belongs to or a live
        parent of one."""
        if self.ids is not None:
            return column.in_(self.ids[0])
        if self._parents is None:
            self._parents = _get_admin_accessible_team_ids_cte(
                self.user_id, None, self.declarative_base, max_depth=5
            )
        return column.in_(select(self._parents.c.id))

    def down(self, column: Any) -> Any:
        """``column`` names a team the requester belongs to or a live
        sub-team of one."""
        if self.ids is not None:
            return column.in_(self.ids[1])
        if self._sub_teams is None:
            self._sub_teams = _live_sub_team_ids_cte(
                self.user_id, self.declarative_base
            )
        return column.in_(select(self._sub_teams.c.id))

    def administers(self, column: Any) -> Any:
        """``column`` names a live team the requester is an admin of (that
        very team, not a parent of it). Never null, so it can be negated."""
        return _live_membership_in(
            column,
            self.user_id,
            self.declarative_base,
            role_ids=admin_role_ids(self.declarative_base),
        )


# The statement that resolves a reach, built once per declarative base with
# the requester as a bound parameter. Building it (two recursive CTEs and
# their aliases) cost about as much as running it, on every request (RPG,
# 2026-12-23: a sixth of an authenticated GET's CPU was spent in SQLAlchemy
# constructing selectables). Only the statement is kept: every reach is
# still read afresh in its own request. "now" is the database's own
# (``func.now()``), so a statement built earlier checks expiry at run time.
# Kept on the base, as its table classes are (``_pydantic_models``): the
# statement names those classes, so a cache elsewhere would keep a discarded
# base alive.
_REACH_USER = "zephyrex_reach_user_id"
# Past this many explicit noes naming one requester, each statement reads the
# table again rather than carry every id.
MAX_RESOLVED_DENIALS = 200
_REACH_WALK_ATTR = "_zephyrex_reach_walk"
# The noes naming the bound user, whose teams and their parents are bound
# too; kept on the base like the walk, and as costly to build.
_REACH_UP = "zephyrex_reach_up"
_DENIALS_WALK_ATTR = "_zephyrex_denials_walk"


def _reach_walk(declarative_base: Any) -> Any:
    """The walk resolving a reach under ``declarative_base``: rows of a team
    id and whether it was found going down (1) or up (0), for the user
    bound to ``_REACH_USER``. Two threads building it at once build the
    same statement; either may be kept."""
    walk = declarative_base.__dict__.get(_REACH_WALK_ATTR)
    if walk is not None:
        return walk
    user: BindParameter[Any] = bindparam(_REACH_USER)
    parents = _get_admin_accessible_team_ids_cte(
        user, None, declarative_base, max_depth=5
    )
    sub_teams = _live_sub_team_ids_cte(user, declarative_base)
    walk = union_all(
        select(parents.c.id, literal(0).label("down")),
        select(sub_teams.c.id, literal(1).label("down")),
    )
    setattr(declarative_base, _REACH_WALK_ATTR, walk)
    return walk


def _denied_subjects(
    db: Session, denial_db_cls: Any, memo: _ReachMemo
) -> Optional[frozenset]:
    """The ids of every person and team a live denial names, expired ones too;
    None past MAX_DENIED_SUBJECTS. Asked once in DENIALS_SEEN_TTL_SECONDS
    per process, so whoever none names pays for none. A request that has just
    written a denial, a team or a membership asks for itself."""
    engine = db.get_bind().engine
    known = _denials_seen
    now = time.monotonic()
    seen = known.get(engine)
    if seen is not None and not memo.wrote and now - seen[0] < DENIALS_SEEN_TTL_SECONDS:
        return seen[1]
    named = (
        select(denial_db_cls.user_id, denial_db_cls.team_id)
        .where(denial_db_cls.deleted_at.is_(None))
        .distinct()
        .limit(MAX_DENIED_SUBJECTS + 1)
    )
    rows = db.execute(named).all()
    subjects = (
        frozenset(str(subject) for row in rows for subject in row if subject)
        if len(rows) <= MAX_DENIED_SUBJECTS
        else None
    )
    if not memo.wrote:
        known[engine] = (now, subjects)
    return subjects


def _denials_walk(denial_db_cls: Any, declarative_base: Any) -> Any:
    """The statement reading the live noes naming the user bound to
    ``_REACH_USER``, reached by the teams bound to ``_REACH_UP``."""
    kept = declarative_base.__dict__.get(_DENIALS_WALK_ATTR)
    if kept is not None and kept[0] is denial_db_cls:
        return kept[1]
    up: BindParameter[Any] = bindparam(_REACH_UP, expanding=True)
    naming = select(
        denial_db_cls.resource_type,
        denial_db_cls.resource_id,
        *(getattr(denial_db_cls, level.denial_field) for level in PermissionType),
    ).where(
        _denial_names(
            denial_db_cls,
            bindparam(_REACH_USER),
            lambda team_id: team_id.in_(up),
            declarative_base,
        )
    )
    setattr(declarative_base, _DENIALS_WALK_ATTR, (denial_db_cls, naming))
    return naming


def _denials_naming(
    user_id: str, up: tuple, db: Session, declarative_base: Any, memo: _ReachMemo
) -> Optional[tuple]:
    """The live noes naming ``user_id``, whose teams and their parents are
    ``up``: each the table and id of its record and the flags it sets. None
    past MAX_RESOLVED_DENIALS."""
    denial_db_cls = _denial_class(declarative_base)
    if denial_db_cls is None:
        return ()
    subjects = _denied_subjects(db, denial_db_cls, memo)
    # A no to a role names its team too, and binds live members of that team
    # only: ``up`` holds every such team.
    if subjects is not None and subjects.isdisjoint((str(user_id), *map(str, up))):
        return ()
    flags = [level.denial_field for level in PermissionType]
    naming = _denials_walk(denial_db_cls, declarative_base)
    found = db.execute(
        naming.limit(MAX_RESOLVED_DENIALS + 1),
        {_REACH_USER: user_id, _REACH_UP: list(up)},
    ).all()
    if len(found) > MAX_RESOLVED_DENIALS:
        return None
    return tuple(
        sorted(
            (table, record_id, tuple(f for f, is_set in zip(flags, said) if is_set))
            for table, record_id, *said in found
        )
    )


def _team_reach(user_id: str, db: Any, declarative_base: Any) -> _TeamReach:
    """``user_id``'s reach: resolved once in a request scope (with a session
    to read it on), the recursive walks anywhere else."""
    memo = _reach_memo.get()
    if memo is None or not memo.open or not isinstance(db, Session):
        return _TeamReach(user_id, declarative_base)
    key = (id(declarative_base), user_id)
    now = time.monotonic()
    found = memo.reaches.get(key)
    if found is not None and now - found[0] < TEAM_REACH_TTL_SECONDS:
        return _TeamReach(user_id, declarative_base, *found[1:])
    up: set = set()
    down: set = set()
    walk = _reach_walk(declarative_base)
    for team_id, is_down in db.execute(walk, {_REACH_USER: user_id}):
        if team_id is not None:
            (down if is_down else up).add(team_id)
    ids = (tuple(sorted(up)), tuple(sorted(down)))
    denials = _denials_naming(user_id, ids[0], db, declarative_base, memo)
    memo.reaches[key] = (now, ids, denials)
    return _TeamReach(user_id, declarative_base, ids, denials)


def _in_live_team_hierarchy(
    team_id_column: Any,
    user_id: str,
    declarative_base: Any,
    reach: Optional[_TeamReach] = None,
) -> Any:
    """Whether ``team_id_column`` names a team the user reaches through their
    live memberships, in either direction: a team they belong to, its live
    parents (up to the depth team-scoped records reach), or its live
    sub-teams at any depth. Siblings and cousins are not reached: the walk
    goes up from a membership or down from one, never up and then down.

    This is the reach the users rule gives a requester, kept in one place so
    every read of team members (the users rule, a team's member list) names
    exactly the people that rule shows. ``reach`` is the requester's, when
    already found (``_team_reach``); the walks otherwise."""
    if reach is None:
        reach = _TeamReach(user_id, declarative_base)
    return or_(reach.up(team_id_column), reach.down(team_id_column))


def _shares_live_team(
    users_db_cls: Any,
    user_id: str,
    declarative_base: Any,
    reach: Optional[_TeamReach] = None,
) -> Any:
    """The users rule's shared-team grant: the users with an enabled,
    unexpired, undeleted membership in a team the requester reaches through
    their own live memberships (``_in_live_team_hierarchy``).

    An uncorrelated ``users.id IN (SELECT user_id FROM user_teams ...)``,
    not an EXISTS correlated to each user: OR'd with the other grants, the
    EXISTS made SQLite read every user and run it once per row, and after
    ANALYZE the planner drove the whole statement from it (the users filter
    for a one-team requester went from 62 ms to 7 s, sf-lat-04). The IN set
    is built once and every branch of the OR stays an index lookup."""
    from zephyrex.logic.BLL_Auth import UserTeamModel

    user_team_db_cls = UserTeamModel.DB(declarative_base)
    return users_db_cls.id.in_(
        select(user_team_db_cls.user_id).where(
            _in_live_team_hierarchy(
                user_team_db_cls.team_id, user_id, declarative_base, reach
            ),
            user_team_db_cls.enabled == True,
            _active(user_team_db_cls),
        )
    )


def admin_role_ids(declarative_base: Any) -> CTE:
    """A recursive CTE of the roles that administer a team: the admin role
    (``ADMIN_ROLE_ID``) and every role that extends it, by ``parent_id``
    ancestry by id (superadmin among them). This is the one admin rule:
    the team-record filter and ``TeamAuthority`` both ask it.

    A role's name and its depth in the tree rank nothing. Names are not
    unique, and every team's admins create roles of their own, so ranking by
    either let a team's ``mod`` (extending ``user``, at the admin's depth)
    administer the team, and a role named ``user`` one level down lift every
    plain member of every team.

    A deleted or expired role extends nothing, and ends the walk down
    through it. The recursion is a ``UNION`` over ids alone, so a cyclic
    tree (which the role manager refuses, but a direct write could make)
    ends the walk too."""
    from zephyrex.logic.BLL_Auth import RoleModel

    role_db_cls = RoleModel.DB(declarative_base)
    admin = aliased(role_db_cls)
    admin_roles = (
        select(admin.id.label("id"))
        .where(admin.id == env("ADMIN_ROLE_ID"))
        .where(_active(admin))
        .cte(recursive=True)
    )
    reached = aliased(admin_roles)
    child = aliased(role_db_cls)
    return admin_roles.union(
        select(child.id.label("id"))
        .select_from(child)
        .join(reached, child.parent_id == reached.c.id)
        .where(_active(child))
    )


def role_extends_admin(db: Session, declarative_base: Any, role_id: str) -> bool:
    """Whether ``role_id`` is the admin role or extends it (``admin_role_ids``)."""
    admin_roles = admin_role_ids(declarative_base)
    found = db.execute(
        select(admin_roles.c.id).where(admin_roles.c.id == role_id).limit(1)
    )
    return found.first() is not None


def administers_a_team(db: Session, declarative_base: Any, user_id: str) -> bool:
    """Whether ``user_id`` administers any live team: an enabled, unexpired,
    undeleted membership of an undeleted team under the admin role or one
    that extends it (``admin_role_ids``)."""
    from zephyrex.logic.BLL_Auth import TeamModel

    team_db_cls = TeamModel.DB(declarative_base)
    found = db.execute(
        select(team_db_cls.id)
        .where(
            team_db_cls.deleted_at.is_(None),
            _live_membership_in(
                team_db_cls.id,
                user_id,
                declarative_base,
                admin_role_ids(declarative_base),
            ),
        )
        .limit(1)
    )
    return found.first() is not None


def live_membership_filters(user_team_db_cls: Any, declarative_base: Any) -> list[Any]:
    """The conditions on a membership row (``user_team_db_cls``) that make it
    grant: enabled, not deleted, not expired, its team not deleted. Put them
    in the query that reads that row itself: the team check correlates to
    the membership's own ``team_id``, and SQLAlchemy correlates a subquery
    only to the SELECT directly around it, so an outer column (roles.team_id)
    would pull its table into the EXISTS and match any live team."""
    from zephyrex.logic.BLL_Auth import TeamModel

    return [
        user_team_db_cls.enabled == True,
        _active(user_team_db_cls),
        _live_team(TeamModel.DB(declarative_base), user_team_db_cls.team_id),
    ]


def _live_membership_in(
    team_id_column: Any,
    user_id: str,
    declarative_base: Any,
    role_ids: Optional[CTE] = None,
) -> Any:
    """Whether ``user_id`` belongs to the team ``team_id_column`` names
    through an enabled, unexpired, undeleted membership, the team itself not
    deleted (TeamAuthority's live membership); held under one of
    ``role_ids`` when given (``admin_role_ids``: the team's admins)."""
    from zephyrex.logic.BLL_Auth import UserTeamModel

    user_team_db_cls = UserTeamModel.DB(declarative_base)
    conditions = [
        user_team_db_cls.user_id == user_id,
        user_team_db_cls.team_id == team_id_column,
        *live_membership_filters(user_team_db_cls, declarative_base),
    ]
    if role_ids is not None:
        conditions.append(user_team_db_cls.role_id.in_(select(role_ids.c.id)))
    return exists().where(and_(*conditions))


def administers_team(
    db: Session, declarative_base: Any, user_id: str, team_id: Any
) -> bool:
    """Whether ``user_id`` administers the live team ``team_id``: a live
    membership of it under the admin role or one that extends it (the rule
    the team-record DELETE filter applies)."""
    return is_live_member(
        db,
        declarative_base,
        user_id,
        team_id,
        role_ids=admin_role_ids(declarative_base),
    )


def is_live_member(
    db: Session,
    declarative_base: Any,
    user_id: str,
    team_id: Any,
    role_ids: Optional[CTE] = None,
) -> bool:
    """Whether ``user_id`` belongs to the live team ``team_id`` through an
    enabled, unexpired, undeleted membership (``_live_membership_in``); held
    under one of ``role_ids`` when given."""
    if not team_id:
        return False
    found = db.execute(
        select(literal(1)).where(
            _live_membership_in(
                literal(str(team_id)), user_id, declarative_base, role_ids=role_ids
            )
        )
    )
    return found.first() is not None


def _server_rows_kept(
    resource_db_cls: Any, required_permission_level: PermissionType
) -> list[Any]:
    """The restriction that keeps a row the server wrote the server's to
    edit or delete (``server_row_modifiable_by``), for a requester who is
    neither ROOT nor SYSTEM; none at other levels."""
    if (
        not hasattr(resource_db_cls, "created_by_user_id")
        or required_permission_level not in SERVER_ROW_MODIFYING_LEVELS
    ):
        return []
    return [
        or_(
            resource_db_cls.created_by_user_id.is_(None),
            resource_db_cls.created_by_user_id.notin_(
                [ROOT_ID, SYSTEM_ID, TEMPLATE_ID]
            ),
        )
    ]


def _role_filter(
    user_id: str,
    role_db_cls: Any,
    declarative_base: Any,
    required_permission_level: PermissionType,
) -> Any:
    """The rule for roles, for a requester who is neither ROOT nor SYSTEM.

    A system role (no team, written by the server: the seeded ones) is
    everyone's to read and nobody's to change; a teamless row anyone else
    wrote below the manager (which refuses one) is nobody's. A team's role is read by the team's live members and edited,
    deleted or shared by its live admins (``_live_membership_in``), as
    ``TeamAuthority`` rules every write to it; a role the server wrote stays
    the server's to edit or delete. Nothing else grants: not having created
    the role (a creator who leaves the team keeps none of its roles), not a
    parent team, a pending invitation or a Permission row. A deleted role is
    ROOT's alone."""
    conditions: list[Any]
    if required_permission_level == PermissionType.VIEW:
        conditions = [
            or_(
                and_(
                    role_db_cls.team_id.is_(None),
                    role_db_cls.created_by_user_id.in_(
                        [ROOT_ID, SYSTEM_ID, TEMPLATE_ID]
                    ),
                ),
                _live_membership_in(role_db_cls.team_id, user_id, declarative_base),
            )
        ]
    elif required_permission_level in (
        PermissionType.EDIT,
        PermissionType.DELETE,
        PermissionType.SHARE,
    ):
        conditions = [
            _live_membership_in(
                role_db_cls.team_id,
                user_id,
                declarative_base,
                role_ids=admin_role_ids(declarative_base),
            ),
            *_server_rows_kept(role_db_cls, required_permission_level),
        ]
    else:
        return false()
    return and_(role_db_cls.deleted_at.is_(None), *conditions)


def _resolve_db_class(resource_cls: Type[Any], declarative_base) -> Type[Any]:
    """Resolve a resource class to its SQLAlchemy model class.

    Handles three cases:
    - Already a SQLAlchemy model (has ``__tablename__``): returned as-is.
    - Pydantic model with ``DatabaseMixin`` (has ``.DB()``): resolved via
      ``resource_cls.DB(declarative_base)``.
    - Fallback: returned as-is (assumed SQLAlchemy).
    """
    if hasattr(resource_cls, "__tablename__"):
        return resource_cls
    elif hasattr(resource_cls, "DB"):
        return resource_cls.DB(declarative_base)  # type: ignore[no-any-return]
    else:
        return resource_cls


def _build_direct_permission_filter(
    user_id: str,
    resource_cls: Type[Any],
    reach: _TeamReach,
    db: Session,
    required_permission_level: "PermissionType",
    declarative_base,
):
    """
    Generates a SQLAlchemy filter expression to check for direct permissions
    assigned via the Permission table (user, team, or role-based).

    Args:
        user_id: The ID of the user requesting access
        resource_cls: The model class being accessed
        reach: The requester's team reach (``_team_reach``)
        db: Database session
        required_permission_level: Required permission type
        declarative_base: The declarative base to use for accessing SQLAlchemy models

    Returns:
        SQLAlchemy expression for direct permission checks
    """
    # Local imports to break cycle
    from zephyrex.database.DatabaseManager import DatabaseManager
    from zephyrex.logic.BLL_Auth import UserTeamModel

    # The Permission row is owned by the ``acl_rbac`` extension. Without
    # it loaded, no direct/team/role permission rows exist — every branch
    # below evaluates to ``False`` against an empty exists()-style
    # ``SELECT 1 WHERE FALSE``, so the caller's overall permission
    # filter is fail-closed by construction.
    permission_db_cls = _permission_class(declarative_base)
    if permission_db_cls is None:
        from sqlalchemy import literal

        return literal(False)
    user_team_db_cls = UserTeamModel.DB(declarative_base)

    resource_db_cls = _resolve_db_class(resource_cls, declarative_base)

    permission_field = getattr(permission_db_cls, required_permission_level.value)

    # Each grant is an uncorrelated ``id IN (SELECT resource_id FROM
    # permissions ...)``, not an EXISTS correlated to each row: OR'd with
    # the owner and team grants, the EXISTS made SQLite read the whole
    # resource table and run it once per row, and after ANALYZE the planner
    # drove the statement from it (message.list went from 258 ms to 57 s of
    # database time; sf-lat-04). The IN sets are built once, and every
    # branch of the OR is an index lookup on the resource's primary key.
    granted = [
        permission_db_cls.resource_type == resource_db_cls.__tablename__,
        permission_field == True,
        _active(permission_db_cls),  # Check expiration
    ]

    # 1. Direct User Permission
    by_user = select(permission_db_cls.resource_id).where(
        permission_db_cls.user_id == user_id, *granted
    )

    # 2. Team Permission (on a team accessible to the user), naming no role
    by_team = select(permission_db_cls.resource_id).where(
        reach.up(permission_db_cls.team_id),
        permission_db_cls.role_id.is_(None),
        *granted,
    )

    # 3. Team Role Permission: the live members of that very team who hold
    # that very role in it. It once reached the whole team, and its
    # sub-teams, as if it named no role.
    by_team_role = (
        select(permission_db_cls.resource_id)
        .join(
            user_team_db_cls,
            and_(
                user_team_db_cls.team_id == permission_db_cls.team_id,
                user_team_db_cls.role_id == permission_db_cls.role_id,
            ),
        )
        .where(
            user_team_db_cls.user_id == user_id,
            *live_membership_filters(user_team_db_cls, declarative_base),
            *granted,
        )
    )

    # 4. Role Permission (a role the user holds on an accessible team; a
    # role grant names neither a user nor a team)
    user_roles_on_accessible_teams = (
        select(user_team_db_cls.role_id)
        .distinct()
        .where(reach.up(user_team_db_cls.team_id))
        .where(user_team_db_cls.user_id == user_id)
        .where(user_team_db_cls.enabled == True)
        .where(_active(user_team_db_cls))
    )
    by_role = select(permission_db_cls.resource_id).where(
        permission_db_cls.role_id.in_(user_roles_on_accessible_teams),
        permission_db_cls.user_id == None,
        permission_db_cls.team_id == None,
        *granted,
    )

    return or_(
        resource_db_cls.id.in_(by_user),
        resource_db_cls.id.in_(by_team),
        resource_db_cls.id.in_(by_team_role),
        resource_db_cls.id.in_(by_role),
    )


def deniable(db_cls: Any) -> bool:
    """Whether a record of ``db_cls`` can carry an explicit no: not a system
    table (everyone reads those), not one with a closed rule of its own
    (UNDENIABLE_TABLES), and not one that inherits its access: deny its
    parent instead."""
    return (
        getattr(db_cls, "__tablename__", None) not in UNDENIABLE_TABLES
        and not getattr(db_cls, "system", False)
        and not inherits_access(db_cls)
    )


def _denial_class(declarative_base: Any) -> Any:
    """The denials' mapped class, or None in an app without them: one that
    did not load ``acl_rbac``, where nobody can make one. The hook alone
    does not tell: it is the process's, while the table is the app's."""
    hook = _acl_hooks["denial_db_class"]
    metadata = getattr(declarative_base, "metadata", None)
    if hook is None or metadata is None or DENIALS_TABLE not in metadata.tables:
        return None
    return hook(declarative_base)


def _denial_names(
    denial_db_cls: Any,
    user_id: Any,
    reaches: Callable[[Any], Any],
    declarative_base: Any,
) -> Any:
    """Whether a live denial names ``user_id``: themselves, a team they reach
    as a team's grant reaches them (``reaches``, a ``_TeamReach.up``), or a
    role they hold in the team it names with it. Read when the statement
    runs, as is its expiry."""
    from zephyrex.logic.BLL_Auth import UserTeamModel

    membership = UserTeamModel.DB(declarative_base)
    holds_role = exists().where(
        and_(
            membership.user_id == user_id,
            membership.team_id == denial_db_cls.team_id,
            membership.role_id == denial_db_cls.role_id,
            *live_membership_filters(membership, declarative_base),
        )
    )
    return and_(
        _active(denial_db_cls),
        or_(
            denial_db_cls.user_id == user_id,
            and_(denial_db_cls.role_id.is_(None), reaches(denial_db_cls.team_id)),
            holds_role,
        ),
    )


def _unbound_by_denial(
    resource_db_cls: Any, user_id: str, reach: _TeamReach
) -> List[Any]:
    """Whom no denial on a record binds: its owner (``user_id``), whoever
    created it, and the live admins of the very team it is in (not a parent
    team's: they do not administer its records). Otherwise anyone who may
    share a record could shut its owner out. Null-safe, as each is negated."""
    unbound = [
        getattr(resource_db_cls, name).is_not_distinct_from(user_id)
        for name in ("user_id", "created_by_user_id")
        if hasattr(resource_db_cls, name)
    ]
    if hasattr(resource_db_cls, "team_id"):
        unbound.append(reach.administers(resource_db_cls.team_id))
    return unbound


def _denied_ids(
    user_id: str,
    resource_db_cls: Any,
    denial_db_cls: Any,
    reach: _TeamReach,
    declarative_base: Any,
    level: PermissionType,
) -> Any:
    """The ids of ``resource_db_cls`` a live no at ``level`` names
    ``user_id`` for, whether or not it binds them: the ids themselves where
    the reach resolved them, a select otherwise. A no to VIEW is a no to
    every level."""
    flags = {PermissionType.VIEW.denial_field, level.denial_field}
    if reach.denials is not None:
        return tuple(
            record_id
            for table, record_id, said in reach.denials
            if table == resource_db_cls.__tablename__ and not flags.isdisjoint(said)
        )
    return select(denial_db_cls.resource_id).where(
        denial_db_cls.resource_type == resource_db_cls.__tablename__,
        or_(*(getattr(denial_db_cls, flag).is_(True) for flag in sorted(flags))),
        _denial_names(denial_db_cls, user_id, reach.up, declarative_base),
    )


def _bound_records(
    user_id: str,
    resource_db_cls: Any,
    denial_db_cls: Any,
    reach: _TeamReach,
    declarative_base: Any,
    level: PermissionType,
    seen: frozenset,
) -> Any:
    """A select of the records of ``resource_db_cls`` a no keeps ``user_id``
    from, found from the denials (few), not by asking each record; or None
    where nothing is denied."""
    if resource_db_cls in seen:
        return None
    if inherits_access(resource_db_cls):
        below = [
            column.in_(bound)
            for column, bound in _bound_parents(
                user_id,
                resource_db_cls,
                denial_db_cls,
                reach,
                declarative_base,
                level,
                seen,
            )
        ]
        if not below:
            return None
        return select(resource_db_cls.id).where(or_(*below)).correlate(None)
    if not deniable(resource_db_cls):
        return None
    named = _denied_ids(
        user_id, resource_db_cls, denial_db_cls, reach, declarative_base, level
    )
    if isinstance(named, tuple) and not named:
        return None
    return (
        select(resource_db_cls.id)
        .where(
            resource_db_cls.id.in_(named),
            *(
                not_(unbound)
                for unbound in _unbound_by_denial(resource_db_cls, user_id, reach)
            ),
        )
        .correlate(None)
    )


def _bound_parents(
    user_id: str,
    resource_db_cls: Any,
    denial_db_cls: Any,
    reach: _TeamReach,
    declarative_base: Any,
    level: PermissionType,
    seen: frozenset,
) -> List[tuple[Any, Any]]:
    """For each record ``resource_db_cls`` inherits its access from: the
    column naming it, and the select of those a no keeps ``user_id`` from."""
    found = []
    for ref_name in resource_db_cls.permission_references:
        ref_cls = referenced_class(resource_db_cls, ref_name)
        ref_column = getattr(resource_db_cls, f"{ref_name}_id", None)
        if ref_cls is None or ref_column is None:
            continue
        bound = _bound_records(
            user_id,
            ref_cls,
            denial_db_cls,
            reach,
            declarative_base,
            level,
            seen | {resource_db_cls},
        )
        if bound is not None:
            found.append((ref_column, bound))
    return found


def _denials_kept(
    user_id: str,
    resource_db_cls: Any,
    reach: _TeamReach,
    declarative_base: Any,
    level: PermissionType,
) -> List[Any]:
    """The restrictions that keep every record of ``resource_db_cls`` whose
    explicit no binds ``user_id`` at ``level`` out of their reach: ANDed on
    the grants, never among them. None where nothing can be denied.

    Within a request the denied ids are resolved once, with the requester's
    reach, and are part of the key a filter is kept under: someone nobody
    denies anything pays nothing for the rule in a statement. A no made by
    the request itself holds from its next statement. One made elsewhere
    holds from the next request (the first to name that person or team,
    within DENIALS_SEEN_TTL_SECONDS), or TEAM_REACH_TTL_SECONDS on in a
    request that lasts.
    Anywhere else they are one uncorrelated ``NOT IN (SELECT ...)``.

    A record that inherits its access is denied where a record it inherits
    from is, judged by who owns that one, not by who wrote the child."""
    denial_db_cls = _denial_class(declarative_base)
    if denial_db_cls is None:
        return []
    if inherits_access(resource_db_cls):
        return [
            or_(column.is_(None), column.not_in(bound))
            for column, bound in _bound_parents(
                user_id,
                resource_db_cls,
                denial_db_cls,
                reach,
                declarative_base,
                level,
                frozenset(),
            )
        ]
    if not deniable(resource_db_cls):
        return []
    named = _denied_ids(
        user_id, resource_db_cls, denial_db_cls, reach, declarative_base, level
    )
    if isinstance(named, tuple) and not named:
        return []
    return [
        or_(
            resource_db_cls.id.not_in(named),
            *_unbound_by_denial(resource_db_cls, user_id, reach),
        )
    ]


def undenied(
    user_id: str,
    record_db_cls: Any,
    db: Session,
    declarative_base: Any,
    level: PermissionType,
) -> List[Any]:
    """The filters that leave out of a list every record an explicit no
    keeps ``user_id`` from at ``level``: for a list that decides for itself
    who is let in, and so skips the filter that carries them."""
    if is_server_id(user_id):
        return []
    return _denials_kept(
        user_id,
        record_db_cls,
        _team_reach(user_id, db, declarative_base),
        declarative_base,
        level,
    )


def record_denied(
    user_id: str,
    record_db_cls: Any,
    record_id: str,
    db: Session,
    declarative_base: Any,
    level: PermissionType,
) -> bool:
    """Whether an explicit no keeps ``user_id`` from the record at
    ``level``. ROOT and SYSTEM are bound by none."""
    if is_server_id(user_id):
        return False
    kept = _denials_kept(
        user_id,
        record_db_cls,
        _team_reach(user_id, db, declarative_base),
        declarative_base,
        level,
    )
    if not kept:
        return False
    return _is_there(db, record_db_cls, record_id, not_(and_(*kept)))


def unbound_by_denial(
    user_id: str, record_db_cls: Any, record_id: str, db: Session, declarative_base: Any
) -> bool:
    """Whether no denial on the record can bind ``user_id``: its owner, its
    creator, an admin of its team, ROOT or SYSTEM."""
    if is_server_id(user_id):
        return True
    unbound = _unbound_by_denial(
        record_db_cls, user_id, _team_reach(user_id, db, declarative_base)
    )
    if not unbound:
        return False
    return _is_there(db, record_db_cls, record_id, or_(*unbound))


def named_with_team(
    user_id: str,
    team_id: str,
    role_id: Optional[str],
    db: Session,
    declarative_base: Any,
) -> bool:
    """Whether a denial naming the team (with ``role_id``, that role in it)
    would name ``user_id``, as ``_denial_names`` reads one."""
    if role_id is None:
        reach = _team_reach(user_id, db, declarative_base)
        return bool(db.execute(select(reach.up(literal(str(team_id))))).scalar())
    from zephyrex.logic.BLL_Auth import UserTeamModel

    membership = UserTeamModel.DB(declarative_base)
    held = exists().where(
        and_(
            membership.user_id == user_id,
            membership.team_id == team_id,
            membership.role_id == role_id,
            *live_membership_filters(membership, declarative_base),
        )
    )
    return bool(db.query(held).scalar())


def named_by_denial(
    user_id: str, denial_id: str, db: Session, declarative_base: Any
) -> bool:
    """Whether the live denial ``denial_id`` names ``user_id``."""
    denial_db_cls = _denial_class(declarative_base)
    if denial_db_cls is None:
        return False
    reach = _team_reach(user_id, db, declarative_base)
    names = _denial_names(denial_db_cls, user_id, reach.up, declarative_base)
    return bool(
        db.query(exists().where(and_(denial_db_cls.id == denial_id, names))).scalar()
    )


def _inherited_permission_filter(
    user_id: str,
    resource_cls: Type[Any],
    resource_db_cls: Type[Any],
    reach: _TeamReach,
    db: Session,
    declarative_base: Any,
    required_permission_level: PermissionType,
    visited_classes: set,
    minimum_role: Optional[str],
    db_manager: Any,
) -> Any:
    """The filter for a class that inherits its access (``inherits_access``),
    for a requester who is neither ROOT nor SYSTEM: a record is reachable at
    the level one of its referenced records is (a message, through its
    conversation), or through a Permission row on it. Its own owner, team
    and creator columns grant nothing. It is live (not deleted), and a row
    the server wrote is reachable for EDIT or DELETE only by the server
    (``server_row_modifiable_by``), as the write paths hold it."""
    # A grant on the record itself yields to a no on what it inherits from;
    # the grants through a parent carry that parent's own.
    grants = [
        and_(
            _build_direct_permission_filter(
                user_id,
                resource_cls,
                reach,
                db,
                required_permission_level,
                declarative_base,
            ),
            *_denials_kept(
                user_id,
                resource_db_cls,
                reach,
                declarative_base,
                required_permission_level,
            ),
        )
    ]
    for ref_name in resource_db_cls.permission_references:
        ref_cls = referenced_class(resource_db_cls, ref_name)
        ref_column = getattr(resource_db_cls, f"{ref_name}_id", None)
        if ref_cls is None or ref_column is None:
            logger.warning(
                f"Invalid permission reference '{ref_name}' on {resource_cls.__name__}"
            )
            continue
        ref_filter = generate_permission_filter(
            user_id,
            ref_cls,
            db,
            declarative_base,
            required_permission_level,
            _visited_classes=set(visited_classes),
            minimum_role=minimum_role,
            db_manager=db_manager,
        )
        grants.append(ref_column.in_(select(ref_cls.id).where(ref_filter)))

    restrictions = []
    if hasattr(resource_db_cls, "deleted_at"):
        restrictions.append(resource_db_cls.deleted_at.is_(None))
    # The requester is neither ROOT nor SYSTEM (both returned earlier).
    restrictions.extend(_server_rows_kept(resource_db_cls, required_permission_level))
    return and_(or_(*grants), *restrictions)


# Built permission filters, by everything they are built from. A filter is
# a pure function of its arguments, the hooks the ACL and invitation
# extensions registered, the tables mapped on the declarative base and
# ADMIN_ROLE_ID: it reads no row (memberships, grants and expiry are
# evaluated by the database when the statement runs) and holds no clock
# (``now()`` is SQL). Building one cost about 17 ms of ORM aliasing and
# column proxying per read (sf-data-01 profile, 40% of a list call's CPU);
# a requester's next read of the same table reuses it. SQLAlchemy
# expressions are immutable once built, so one is shared across threads and
# statements as a module-level select would be.
#
# Each declarative base holds its own cache, as an attribute: nothing at
# module level refers to a base, so a registry that is dropped (a test's
# app, a rebuilt one) takes its filters with it. A module-level map keyed on
# the base, weakly or not, would keep it alive: every filter refers back to
# its mapped classes and through them to the base.
_PERMISSION_FILTER_CACHE_SIZE = 512
_PERMISSION_FILTERS_ATTR = "_zephyrex_permission_filters"
_permission_filters_init_lock = threading.Lock()


class _PermissionFilterCache:
    """One declarative base's built filters: a bounded LRU under a lock
    (CRUD runs on threadpool workers)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.filters: "OrderedDict[tuple, Any]" = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def get(self, key: tuple) -> Any:
        with self.lock:
            built = self.filters.get(key)
            if built is not None:
                self.filters.move_to_end(key)
                self.hits += 1
            else:
                self.misses += 1
            return built

    def put(self, key: tuple, built: Any) -> Any:
        """Keep ``built``, or the filter another thread kept for ``key``
        meanwhile: every caller shares one."""
        with self.lock:
            kept = self.filters.setdefault(key, built)
            self.filters.move_to_end(key)
            while len(self.filters) > _PERMISSION_FILTER_CACHE_SIZE:
                self.filters.popitem(last=False)
                self.evictions += 1
            return kept


def _permission_filter_cache(declarative_base: Any) -> Optional[_PermissionFilterCache]:
    """``declarative_base``'s filter cache, made on first use; None for a
    base that cannot hold one (the filter is then built each time)."""
    cache = getattr(declarative_base, _PERMISSION_FILTERS_ATTR, None)
    if isinstance(cache, _PermissionFilterCache):
        return cache
    with _permission_filters_init_lock:
        cache = getattr(declarative_base, _PERMISSION_FILTERS_ATTR, None)
        if isinstance(cache, _PermissionFilterCache):
            return cache
        cache = _PermissionFilterCache()
        try:
            setattr(declarative_base, _PERMISSION_FILTERS_ATTR, cache)
        except (AttributeError, TypeError):
            return None
        return cache


def _permission_filter_key(
    user_id: str,
    resource_cls: Any,
    declarative_base: Any,
    required_permission_level: "PermissionType",
    minimum_role: Optional[str],
    include_deleted: bool,
    reach_key: Optional[tuple] = None,
) -> tuple:
    """The key of a filter in its base's cache (the base itself is not in
    it: each base has its own cache). ``reach_key`` is the requester's
    resolved team reach, which a filter built in a request names literally
    (None for one built on the walks)."""
    metadata = getattr(declarative_base, "metadata", None)
    return (
        user_id,
        resource_cls,
        required_permission_level,
        minimum_role,
        include_deleted,
        _acl_hooks["permission_db_class"],
        _acl_hooks["denial_db_class"],
        _invitation_hooks["invitation_db_class"],
        _invitation_hooks["invitee_db_class"],
        len(metadata.tables) if metadata is not None else None,
        env("ADMIN_ROLE_ID"),
        reach_key,
    )


def clear_permission_filter_cache(declarative_base: Any) -> None:
    """Forget the filters built on ``declarative_base`` (tests that rebuild
    its schema)."""
    cache = getattr(declarative_base, _PERMISSION_FILTERS_ATTR, None)
    if isinstance(cache, _PermissionFilterCache):
        with cache.lock:
            cache.filters.clear()


def permission_filter_cache_status(declarative_base: Any) -> Dict[str, int]:
    """How ``declarative_base``'s filter cache is doing: the filters it holds,
    the most it may hold, and its hits, misses and evictions since the process
    started. All 0 (but the capacity) before its first use."""
    cache = getattr(declarative_base, _PERMISSION_FILTERS_ATTR, None)
    if not isinstance(cache, _PermissionFilterCache):
        cache = _PermissionFilterCache()
    with cache.lock:
        return {
            "entries": len(cache.filters),
            "capacity": _PERMISSION_FILTER_CACHE_SIZE,
            "hits": cache.hits,
            "misses": cache.misses,
            "evictions": cache.evictions,
        }


def generate_permission_filter(
    user_id: str,
    resource_cls: Type[Any],
    db: Session,
    declarative_base,
    required_permission_level: "PermissionType" = None,  # type: ignore[assignment]
    _visited_classes: Optional[set] | None = None,
    minimum_role: Optional[str] | None = None,
    db_manager=None,
    include_deleted: bool = False,
):
    """
    Generate a SQLAlchemy filter expression to filter query results based on permissions.

    This is the main entry point for permission-based filtering at the SQL level.
    A filter already built for the same arguments on the same declarative
    base is reused (see ``_PermissionFilterCache``).

    Args:
        user_id: The ID of the user requesting access
        resource_cls: The resource class being queried
        db: Database session. Inside a request scope (``team_reach_scope``) the
            requester's team reach is read on it once, and the filter names those
            teams literally; elsewhere the filter reads no row
        declarative_base: The declarative base to use for accessing SQLAlchemy models
        required_permission_level: The permission level required (default: PermissionType.VIEW)
        _visited_classes: Internal tracking of visited classes to prevent infinite recursion
        minimum_role: Minimum role required (e.g., "user", "admin", "superadmin")
        include_deleted: Also match the resource's own soft-deleted rows (a sync's
            tombstones). Only the resource itself: a record reached through a
            deleted parent is still refused, the parent's own tombstone covering it

    Returns:
        A SQLAlchemy filter expression to be used in query.filter()
    """
    if required_permission_level is None:
        required_permission_level = PermissionType.VIEW
    reach = (
        None if is_server_id(user_id) else _team_reach(user_id, db, declarative_base)
    )
    cache = (
        None
        if _visited_classes is not None
        else _permission_filter_cache(declarative_base)
    )
    key: tuple = ()
    if cache is not None:
        key = _permission_filter_key(
            user_id,
            resource_cls,
            declarative_base,
            required_permission_level,
            minimum_role,
            include_deleted,
            reach.key if reach is not None else None,
        )
        built = cache.get(key)
        if built is not None:
            return built
    built = _build_permission_filter(
        user_id,
        resource_cls,
        db,
        declarative_base,
        required_permission_level,
        _visited_classes,
        minimum_role,
        db_manager,
        include_deleted,
        reach,
    )
    return cache.put(key, built) if cache is not None else built


def _build_permission_filter(
    user_id: str,
    resource_cls: Type[Any],
    db: Session,
    declarative_base,
    required_permission_level: "PermissionType" = None,  # type: ignore[assignment]
    _visited_classes: Optional[set] | None = None,
    minimum_role: Optional[str] | None = None,
    db_manager=None,
    include_deleted: bool = False,
    reach: Optional[_TeamReach] = None,
):
    """``generate_permission_filter``'s filter, built afresh (the arguments
    are documented there; ``reach`` is the requester's, when found)."""
    if required_permission_level is None:
        required_permission_level = PermissionType.VIEW

    # Get SQLAlchemy models using the declarative base
    resource_db_cls = _resolve_db_class(resource_cls, declarative_base)

    # 0. Root/System User Check
    if is_root_id(user_id):
        # Root can see everything, including deleted records
        return true()
    if is_system_id(user_id):
        # SYSTEM is used for internal operations (extension hooks, validation
        # lookups, automated record management) and must be able to view any
        # record. Modifications go through manager-layer checks.
        return true()

    # Initialize recursion guard
    if _visited_classes is None:
        _visited_classes = set()

    # Prevent infinite recursion
    if resource_cls in _visited_classes:
        logger.warning(
            f"Recursive permission check detected and stopped for {resource_cls.__name__}"
        )
        return false()  # Prevent cycles by returning false

    _visited_classes.add(resource_cls)

    # Default behavior is to deny permission
    conditions = []

    # Check system flag - only ROOT_ID and SYSTEM_ID can access system tables
    if hasattr(resource_cls, "system") and getattr(resource_cls, "system", False):
        # For VIEW operations, allow all users to access system entities
        if required_permission_level == PermissionType.VIEW:
            return true()  # Allow all users to view system entities
        # For all other operations, only allow system users
        if not is_server_id(user_id):
            return false()  # Non-system users can't modify system-flagged tables

    if resource_db_cls.__tablename__ == DENIALS_TABLE:
        return false()  # the server's alone (AccessDenialManager serves them)

    if resource_db_cls.__tablename__ == ROLES_TABLE:
        return _role_filter(
            user_id,
            resource_db_cls,
            declarative_base,
            required_permission_level,
        )

    # The teams the requester reaches (resolved once per request, when
    # generate_permission_filter found them; the walks otherwise).
    if reach is None:
        reach = _team_reach(user_id, db, declarative_base)

    if inherits_access(resource_db_cls):
        return _inherited_permission_filter(
            user_id,
            resource_cls,
            resource_db_cls,
            reach,
            db,
            declarative_base,
            required_permission_level,
            _visited_classes,
            minimum_role,
            db_manager,
        )

    # Deleted records are visible only to ROOT. This is an AND restriction
    # applied at the end; placing it in ``conditions`` (OR'd) would grant
    # access to every non-deleted record.

    # 1. Direct Ownership Check. A membership's holder views, changes and
    # leaves it, but does not share it: only the team's admins do (finding 7).
    if (
        hasattr(resource_db_cls, "user_id")
        and resource_db_cls.__tablename__
        not in [
            "invitations",
            INVITEES_TABLE,
        ]
        and not (
            resource_db_cls.__tablename__ == MEMBERSHIPS_TABLE
            and required_permission_level == PermissionType.SHARE
        )
    ):
        conditions.append(resource_db_cls.user_id == user_id)

    # Record Creator Check - Grant access to users who created the record
    if hasattr(
        resource_db_cls, "created_by_user_id"
    ) and resource_db_cls.__tablename__ not in ["invitations", INVITEES_TABLE]:
        conditions.append(resource_db_cls.created_by_user_id == user_id)

    # 2. Team Membership Check with role sufficiency
    if hasattr(resource_db_cls, "team_id") and resource_db_cls.__tablename__ not in [
        "invitations",
        INVITEES_TABLE,
    ]:
        team_filter = reach.up(resource_db_cls.team_id)

        # For VIEW level, team membership alone grants visibility on team-scoped
        # records. For modifying levels, an additional admin-role check is layered
        # below.
        if required_permission_level == PermissionType.VIEW:
            conditions.append(team_filter)

        # Add role sufficiency check if level > VIEW
        if required_permission_level in [
            PermissionType.EDIT,
            PermissionType.DELETE,
            PermissionType.SHARE,
        ]:
            # A live member of the record's own team whose role administers
            # it (admin_role_ids, the rule TeamAuthority applies). A deleted
            # team's admins keep no hold on its records, as its members keep
            # no view of them.
            conditions.append(
                _live_membership_in(
                    resource_db_cls.team_id,
                    user_id,
                    declarative_base,
                    role_ids=admin_role_ids(declarative_base),
                )
            )

    # 3. System Record Access Logic - Apply to both user_id and created_by_user_id
    # ROOT_ID-created records are restricted to ROOT_ID only. The non-ROOT viewer
    # is filtered out via a final AND restriction below; these rules must NOT be
    # appended to ``conditions`` (which is OR'd) since doing so would grant access
    # to every non-ROOT record.
    # SYSTEM_ID- and TEMPLATE_ID-owned records (user_id) are only modifiable
    # by ROOT_ID and SYSTEM_ID: an AND restriction at the end of this function,
    # since a Python ``if`` on a column comparison is never true (#275).

    # The users table has its own complete VIEW rule (section 5); the system
    # accounts are SYSTEM-created, so this grant would expose them.
    if hasattr(resource_db_cls, "created_by_user_id") and (
        resource_db_cls.__tablename__
        not in ["invitations", INVITEES_TABLE, USERS_TABLE, MEMBERSHIPS_TABLE]
    ):
        # SYSTEM_ID-created records: viewable by all only on a model that
        # shares them (shared_when_system); TEMPLATE_ID-created ones always.
        # EDIT/DELETE are restricted to ROOT_ID and SYSTEM_ID via the
        # universal-deny return below.
        if required_permission_level == PermissionType.VIEW:
            if shared_when_system(resource_db_cls):
                conditions.append(resource_db_cls.created_by_user_id == SYSTEM_ID)
            conditions.append(resource_db_cls.created_by_user_id == TEMPLATE_ID)
        else:
            # For modifying operations, non-system users cannot edit SYSTEM/TEMPLATE
            # records. Don't add a positive grant here, and don't add a deny that
            # blocks unrelated records.
            pass

    # 5. Special Table Logic for Users. A user sees themselves, and for VIEW
    # the users they share a live team hierarchy with: both memberships
    # enabled, unexpired and not deleted, in a team that is not deleted, the
    # requester's side reaching up through live parent teams (as team-scoped
    # records do) and down through live sub-teams at any depth. A pending
    # invitation is not a shared team. ROOT and SYSTEM returned above; an
    # explicit Permission row on the user (section 4) also grants. Anyone
    # else is invisible, so a server-side lookup of an arbitrary account
    # (login, registration, invitation acceptance) runs as ROOT or SYSTEM,
    # never as the requester.
    if resource_db_cls.__tablename__ == USERS_TABLE:
        conditions.append(resource_db_cls.id == user_id)

        if required_permission_level == PermissionType.VIEW:
            conditions.append(
                _shares_live_team(resource_db_cls, user_id, declarative_base, reach)
            )

    # Special Table Logic for Teams
    if resource_db_cls.__tablename__ == "teams":
        # For teams, return only these conditions (no default permission logic).
        # The team's creator holds it at every level.
        created = resource_db_cls.created_by_user_id == user_id
        if required_permission_level == PermissionType.VIEW:
            # A member sees their teams and the parents of their teams; a
            # pending invitee, the invited team alone, to answer it (finding
            # 6), not its parents.
            seen = [
                reach.up(resource_db_cls.id),
                created,
            ]
            invited = _invited_team_ids(user_id, declarative_base)
            if invited is not None:
                seen.append(resource_db_cls.id.in_(invited))
            return or_(*seen)
        # Changing a team takes what changing its records takes: a live
        # membership in that team under a role that administers it. Neither
        # a plain membership nor one in a sub-team gives more than VIEW.
        return or_(
            _live_membership_in(
                resource_db_cls.id,
                user_id,
                declarative_base,
                role_ids=admin_role_ids(declarative_base),
            ),
            created,
        )

    # Special Table Logic for Invitations
    if resource_db_cls.__tablename__ == "invitations":
        # For invitations, we use restrictive logic instead of additive logic
        if required_permission_level != PermissionType.VIEW:
            # Changing an invitation (its code, uses, expiry) changes who may
            # join the team, so it takes the team's admin, as a role grant
            # does (TeamAuthority); a public invitation, its creator. Seeing
            # one (a member, an invitee) gives nothing above VIEW.
            return or_(
                and_(
                    resource_db_cls.team_id.isnot(None),
                    _live_membership_in(
                        resource_db_cls.team_id,
                        user_id,
                        declarative_base,
                        role_ids=admin_role_ids(declarative_base),
                    ),
                ),
                resource_db_cls.created_by_user_id == user_id,
            )
        invitation_conditions = []

        # Users can see invitations to teams they're members of
        # But only if the invitation has a team_id (not public invitations with team_id=NULL)
        team_invitations_filter = and_(
            resource_db_cls.team_id.isnot(
                None
            ),  # Only team invitations, not public ones
            reach.up(resource_db_cls.team_id),
        )
        invitation_conditions.append(team_invitations_filter)

        # Users can see public invitations (no team_id) only if they created them
        public_invitations_created_filter = and_(
            resource_cls.team_id.is_(None),  # Only public invitations
            resource_cls.created_by_user_id == user_id,  # That they created
        )
        invitation_conditions.append(public_invitations_created_filter)

        # The user an invitation names reads it, as an invitee row naming
        # them does below: the team set no longer counts invitations
        # (finding 6), so this is said here.
        invitation_conditions.append(resource_db_cls.user_id == user_id)

        # Users can see invitations if they have an Invitee record for that
        # invitation. The invitee table is owned by ``auth_invitations``;
        # this branch only runs when the resource table itself is
        # ``invitations``, which the extension creates — so the hook is
        # guaranteed to be registered before we reach this code.
        invitee_db_class_hook = _invitation_hooks["invitee_db_class"]
        Invitee_db_cls = (
            invitee_db_class_hook(declarative_base)
            if invitee_db_class_hook is not None
            else None
        )
        if Invitee_db_cls is not None:
            user_invited_filter = exists().where(
                and_(
                    Invitee_db_cls.invitation_id == resource_db_cls.id,
                    Invitee_db_cls.user_id == user_id,
                )
            )
            invitation_conditions.append(user_invited_filter)

        # For invitations, return only these conditions (no default permission logic)
        return or_(*invitation_conditions) if invitation_conditions else false()

    # Special Table Logic for invitee rows. Each names a person invited to a
    # team (their email), so it is closed like the invitation itself: its
    # own rule alone decides, with no owner, team, creator or direct-grant
    # access besides. VIEW goes to the invitation's team admins, the
    # invitation's creator and the user the row names (its user_id; an
    # account email is not verified, so it names no one); EDIT and above to
    # the admins and the creator. An invitee
    # answers their own invitation through the manager, which writes as
    # ROOT once it has matched them.
    if resource_db_cls.__tablename__ == INVITEES_TABLE:
        # Invitation row is owned by ``auth_invitations``; resolved
        # through the hook so core never imports the extension directly.
        invitation_db_class_hook = _invitation_hooks["invitation_db_class"]
        invitation_db_cls = (
            invitation_db_class_hook(declarative_base)
            if invitation_db_class_hook is not None
            else None
        )
        if invitation_db_cls is None:
            return false()

        handed_out_by_reader = select(invitation_db_cls.id).where(
            or_(
                invitation_db_cls.created_by_user_id == user_id,
                and_(
                    invitation_db_cls.team_id.isnot(None),
                    _live_membership_in(
                        invitation_db_cls.team_id,
                        user_id,
                        declarative_base,
                        role_ids=admin_role_ids(declarative_base),
                    ),
                ),
            )
        )
        invitee_conditions = [resource_db_cls.invitation_id.in_(handed_out_by_reader)]
        if required_permission_level == PermissionType.VIEW:
            # The row's own user only: an account email is not verified, so
            # a match on it proves nothing.
            invitee_conditions.append(resource_db_cls.user_id == user_id)
        return or_(*invitee_conditions)

    # 4. Direct Permissions via Permission Table (``acl_rbac`` extension).
    # Without the extension, no direct/team/role permission rows exist,
    # so the framework restricts access to the creator-only / team-
    # membership / invitation-driven branches above. This is the
    # documented fail-closed default.
    if _permission_class(declarative_base) is not None:
        direct_permissions = _build_direct_permission_filter(
            user_id,
            resource_cls,
            reach,
            db,
            required_permission_level,
            declarative_base,
        )
        conditions.append(direct_permissions)

    # Combine all conditions with OR
    if not conditions:
        # If no conditions could be generated (e.g., class has no user_id, team_id, permissions)
        # Default to denying access unless root? Or allowing? Let's deny for safety.
        logger.warning(
            f"No permission conditions generated for {resource_cls.__name__} and user {user_id}. Denying access."
        )
        return false()

    final_filter = or_(*conditions)

    # AND restrictions layered on top of the OR'd grants above. Placing these
    # inside the OR list would invert the meaning and grant universal access.
    # Inequality comparisons against NULL evaluate to NULL (treated as FALSE in
    # WHERE), so the ``ROOT_ID`` denials are wrapped to allow NULL values.
    if not is_root_id(user_id):
        # An explicit no beats every grant above.
        final_filter = and_(
            final_filter,
            *_denials_kept(
                user_id,
                resource_db_cls,
                reach,
                declarative_base,
                required_permission_level,
            ),
        )
        if hasattr(resource_db_cls, "deleted_at") and not include_deleted:
            final_filter = and_(final_filter, resource_db_cls.deleted_at.is_(None))
        if hasattr(
            resource_db_cls, "user_id"
        ) and resource_db_cls.__tablename__ not in ["invitations", INVITEES_TABLE]:
            final_filter = and_(
                final_filter,
                or_(
                    resource_db_cls.user_id.is_(None),
                    resource_db_cls.user_id != ROOT_ID,
                ),
            )
        # SYSTEM/TEMPLATE-owned records (user_id) are viewable, copyable,
        # executable and shareable by all, but only ROOT and SYSTEM edit or
        # delete them (#275).
        if (
            hasattr(resource_db_cls, "user_id")
            and resource_db_cls.__tablename__ not in ["invitations", INVITEES_TABLE]
            and not is_system_id(user_id)
            and required_permission_level in SERVER_ROW_MODIFYING_LEVELS
        ):
            final_filter = and_(
                final_filter,
                or_(
                    resource_db_cls.user_id.is_(None),
                    resource_db_cls.user_id.notin_([SYSTEM_ID, TEMPLATE_ID]),
                ),
            )
        if hasattr(resource_db_cls, "created_by_user_id") and (
            resource_db_cls.__tablename__
            not in ["invitations", INVITEES_TABLE, MEMBERSHIPS_TABLE]
        ):
            # ROOT-created records are restricted from non-ROOT viewers, EXCEPT
            # when the row has direct user_id ownership pointing at the viewer.
            # This covers records that ROOT legitimately creates on behalf of a
            # specific user (e.g. a credential created during a root-driven
            # password reset) — without this exception, the viewer would be
            # locked out of their own user-scoped row.
            allow_viewer_owned = []
            if hasattr(resource_db_cls, "user_id"):
                allow_viewer_owned.append(resource_db_cls.user_id == user_id)
            final_filter = and_(
                final_filter,
                or_(
                    resource_db_cls.created_by_user_id.is_(None),
                    resource_db_cls.created_by_user_id != ROOT_ID,
                    *allow_viewer_owned,
                ),
            )
            # SYSTEM/TEMPLATE-owned records are not modifiable by non-system users.
            if not is_system_id(user_id) and required_permission_level in [
                PermissionType.EDIT,
                PermissionType.DELETE,
            ]:
                final_filter = and_(
                    final_filter,
                    or_(
                        resource_db_cls.created_by_user_id.is_(None),
                        and_(
                            resource_db_cls.created_by_user_id != SYSTEM_ID,
                            resource_db_cls.created_by_user_id != TEMPLATE_ID,
                        ),
                    ),
                )

    return final_filter


def live_team_members_filter(
    requester_id: str, team_id: str, users_db_cls: Any, declarative_base: Any
) -> Any:
    """A filter on ``users_db_cls`` for the live members of ``team_id`` the
    requester may list: users with an enabled, unexpired, undeleted
    membership in it, when the team is live and the requester holds a live
    membership in it, in one of its sub-teams, or in one of its parent
    teams (the reach the users rule gives a requester, in both directions,
    so the list names no one that rule hides); ROOT and SYSTEM list any
    team's. Anyone else matches no one, so membership of a team outside the
    requester's hierarchy never shows."""
    from zephyrex.logic.BLL_Auth import TeamModel, UserTeamModel

    team_db_cls = TeamModel.DB(declarative_base)
    user_team_db_cls = UserTeamModel.DB(declarative_base)
    membership = and_(
        user_team_db_cls.user_id == users_db_cls.id,
        user_team_db_cls.team_id == team_id,
        user_team_db_cls.enabled == True,
        _active(user_team_db_cls),
        _live_team(team_db_cls, user_team_db_cls.team_id),
    )
    if is_server_id(requester_id):
        return exists().where(membership)
    return and_(
        exists().where(membership),
        _in_live_team_hierarchy(literal(team_id), requester_id, declarative_base),
    )


def user_has_permission(
    user_id,
    record_cls,
    record_id,
    db,
    permission_type: PermissionType,
    declarative_base=None,
    db_manager=None,
) -> bool:
    """
    Check if a user has a specific permission for a record.

    This is the single parameterized entry point for permission-type checks.
    ``user_can_edit``, ``user_can_share``, and the ADE ``user_has_*`` helpers
    all delegate here.

    Args:
        user_id: The ID of the user requesting access
        record_cls: The model class
        record_id: The ID of the record to check
        db: Database session
        permission_type: The PermissionType to check (EDIT, SHARE, etc.)
        declarative_base: The declarative base to use for accessing SQLAlchemy models
        db_manager: Database manager instance (optional, takes precedence over declarative_base)

    Returns:
        bool: True if user has the requested permission, False otherwise
    """
    if db_manager and hasattr(db_manager, "Base"):
        declarative_base = db_manager.Base
    elif declarative_base is None:
        raise ValueError(
            "Either declarative_base or db_manager is required for permission checks"
        )

    result, _ = check_permission(
        user_id, record_cls, record_id, db, declarative_base, permission_type
    )
    return bool(result == PermissionResult.GRANTED)


def user_can_edit(
    user_id, record_cls, record_id, db, declarative_base=None, db_manager=None
):
    """Check if a user has edit permission for a record."""
    return user_has_permission(
        user_id,
        record_cls,
        record_id,
        db,
        PermissionType.EDIT,
        declarative_base,
        db_manager,
    )


def user_can_share(
    user_id, record_cls, record_id, db, declarative_base=None, db_manager=None
):
    """Check if a user has share permission for a record."""
    return user_has_permission(
        user_id,
        record_cls,
        record_id,
        db,
        PermissionType.SHARE,
        declarative_base,
        db_manager,
    )


def auto_determine_create_permission_reference(cls):
    """
    Automatically determine and set create_permission_reference for a class
    if it has exactly one permission reference.

    Args:
        cls: The model class to update
    """
    if hasattr(cls, "permission_references") and len(cls.permission_references) == 1:
        cls.create_permission_reference = cls.permission_references[0]
    elif hasattr(cls, "permission_references") and len(cls.permission_references) > 1:
        logger.warning(
            f"Multiple permission references in {cls.__name__} but no create_permission_reference defined: {cls.permission_references}"
        )
    return cls


@classmethod  # type: ignore[misc]
def user_has_read_access(
    cls, user_id, record, db, declarative_base=None, minimum_role=None, referred=False
):
    """
    Check if a user has read access to a user record.

    Args:
        user_id: The ID of the user requesting access
        record: The User record to check (can be ID or User instance)
        db: Database session
        declarative_base: The declarative base to use for accessing SQLAlchemy models
        minimum_role: Minimum role required (if applicable)
        referred: Whether this check is part of a referred access check

    Returns:
        bool: True if access is granted, False otherwise
    """
    from zephyrex.database.StaticPermissions import (
        PermissionResult,
        PermissionType,
        check_permission,
        is_root_id,
        is_system_id,
    )

    # ROOT_ID can access everything
    if is_root_id(user_id):
        return True

    # SYSTEM_ID can access most things
    if is_system_id(user_id):
        return True

    # If record is a string (ID), retrieve the actual record
    if isinstance(record, str):
        record_id = record
        record = db.query(cls).filter(cls.id == record_id).first()
        if record is None:
            return False

    # Check for deleted records - only ROOT_ID can see them
    if hasattr(record, "deleted_at") and record.deleted_at is not None:
        return is_root_id(user_id)

    # Users can see their own records
    if user_id == record.id:
        return True

    # For non-referred checks, use the unified permission system
    if not referred and declarative_base is not None:
        result, _ = check_permission(
            user_id, cls, record.id, db, declarative_base, PermissionType.VIEW
        )
        return result == PermissionResult.GRANTED

    return False

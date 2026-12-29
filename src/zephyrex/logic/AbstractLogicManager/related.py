# SPDX-License-Identifier: AGPL-3.0-or-later
"""The manager of a record's reference, found from its foreign key (SFO #74,
#168).

A model with ``team_id`` references a team, so its manager answers ``team``:
the teams' manager, for the same requester and registry, targeting the team
the current target names::

    membership = UserTeamManager(..., target_id=membership_id)
    membership.team.target.name
    membership.team.parent.target     # and on, one reference at a time

The reference is the column's foreign key, so ``created_by_user_id`` answers
``created_by_user`` with the users' manager. Each read is the requester's own:
a record they may not see is a 404, as it is anywhere else.

Only references (many records to one) are found this way. A manager's children
(``team.roles``) are declared with ``child_manager``, which says what their
target is: a foreign key cannot tell whether a child's target is its parent or
a record of its own.
"""

from typing import TYPE_CHECKING, Any, List, Optional

from sqlalchemy import Table

from zephyrex.pydantic2.util import is_reference_field_name, reference_relationship_name

if TYPE_CHECKING:
    from zephyrex.logic.AbstractLogicManager.manager import AbstractBLLManager


def _table(manager: "AbstractBLLManager") -> Optional[Table]:
    """The table of ``manager``'s model; None for a manager of no model, or
    of an external one (its ``DB`` is an API client)."""
    if manager._model is None:
        return None
    table = getattr(manager.DB, "__table__", None)
    return table if isinstance(table, Table) else None


def _references(manager: "AbstractBLLManager") -> List[str]:
    """The names ``manager``'s model has a reference for, sorted."""
    table = _table(manager)
    if table is None:
        return []
    return sorted(
        reference_relationship_name(column.name)
        for column in table.columns
        if is_reference_field_name(column.name) and column.foreign_keys
    )


def _manager_class(manager: "AbstractBLLManager", name: str) -> Optional[type]:
    """The class managing the table ``<name>_id`` references, or None when the
    model has no such reference or this app no manager for it."""
    table = _table(manager)
    column = None if table is None else table.columns.get(f"{name}_id")
    if column is None or not column.foreign_keys:
        return None
    referenced = next(iter(column.foreign_keys)).target_fullname.rsplit(".", 1)[0]
    registry = manager.model_registry
    base = registry.DB.manager.Base
    for model in registry.bound_models:
        if model.DB(base).__table__.fullname != referenced:
            continue
        for entry in registry.model_relationships:
            if (entry[0].__module__, entry[0].__qualname__) == (
                model.__module__,
                model.__qualname__,
            ):
                found: type = entry[2]
                return found
    return None


def related_manager(
    manager: "AbstractBLLManager", name: str, target_id: Optional[str] = None
) -> Any:
    """See ``AbstractBLLManager.related_manager``."""
    built = manager.__dict__.setdefault("_related", {})
    key = (name, target_id or manager.target_id, target_id is not None)
    if key in built:
        return built[key]
    manager_class = _manager_class(manager, name)
    if manager_class is None:
        raise AttributeError(
            f"{type(manager).__name__} has no related manager {name!r} "
            f"(it has: {', '.join(_references(manager)) or 'none'})"
        )
    if target_id is None and manager.target_id:
        target_id = getattr(manager.target, f"{name}_id", None)
    related = manager_class(
        model_registry=manager.model_registry,
        requester_id=manager.requester.id,
        target_id=target_id,
        target_team_id=manager.target_team_id,
    )
    related._live_only = manager._live_only
    built[key] = related
    return related


def answers(manager: "AbstractBLLManager", name: str) -> bool:
    """Whether ``name`` is a reference ``manager`` gives a manager for. False
    for one built without a registry or a requester, or not built yet."""
    registry = manager.__dict__.get("model_registry")
    if name.startswith("_") or manager.__dict__.get("_requester") is None:
        return False
    if not getattr(registry, "model_relationships", None):
        return False
    return _manager_class(manager, name) is not None

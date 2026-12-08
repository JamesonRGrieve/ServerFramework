# SPDX-License-Identifier: AGPL-3.0-or-later
"""A manager's child managers, built once on first use.

Managers expose their related managers as attributes (``team.roles``,
``invitation.invitees``): the child acts for the same requester on the same
registry, scoped to the parent's target. Each was a hand-written property
with an ``_x = None`` slot in ``__init__``; ``child_manager`` is that
property, declared on the class::

    class TeamManager(AbstractBLLManager):
        roles = child_manager(lambda: RoleManager, target_id=None, parent=True)

``manager`` is a zero-argument callable returning the child's class, so a
child defined later in the module, or imported late to avoid an import
cycle, is resolved only when first used. The built child is stored in the
parent's ``__dict__`` under the attribute's name, which a non-data
descriptor yields to, so later reads cost a plain attribute lookup.
"""

from typing import Any, Callable, Generic, Optional, Type, TypeVar, overload

ChildT = TypeVar("ChildT")


class child_manager(Generic[ChildT]):
    """A child manager for the requester, registry and target of the
    manager it is read from.

    ``target_id`` and ``target_team_id`` name the parent's attributes passed
    on as the child's (None passes none); ``parent`` passes the parent
    itself."""

    def __init__(
        self,
        manager: Callable[[], Type[ChildT]],
        *,
        target_id: Optional[str] = "target_id",
        target_team_id: Optional[str] = "target_team_id",
        parent: bool = False,
    ) -> None:
        self._manager = manager
        self._target_id = target_id
        self._target_team_id = target_team_id
        self._parent = parent
        self._name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    @overload
    def __get__(
        self, obj: None, objtype: Optional[type] = None
    ) -> "child_manager[ChildT]": ...

    @overload
    def __get__(self, obj: object, objtype: Optional[type] = None) -> ChildT: ...

    def __get__(self, obj: Optional[object], objtype: Optional[type] = None) -> Any:
        if obj is None:
            return self
        kwargs: dict[str, Any] = {
            "requester_id": obj.requester.id,  # type: ignore[attr-defined]
            "model_registry": obj.model_registry,  # type: ignore[attr-defined]
        }
        if self._target_id is not None:
            kwargs["target_id"] = getattr(obj, self._target_id)
        if self._target_team_id is not None:
            kwargs["target_team_id"] = getattr(obj, self._target_team_id)
        if self._parent:
            kwargs["parent"] = obj
        child = self._manager()(**kwargs)
        obj.__dict__[self._name] = child
        return child

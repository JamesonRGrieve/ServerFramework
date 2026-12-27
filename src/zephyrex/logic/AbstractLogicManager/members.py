# SPDX-License-Identifier: AGPL-3.0-or-later
"""Methods and properties an extension adds to a manager it does not own
(SFO #21).

An extension declares a member with :func:`manager_member`, naming the
manager class it extends. The function takes the manager as its first
argument; a property is wrapped in ``property()``::

    def _badge_count(users: UserManager) -> int:
        ...

    def _has_badges(users: UserManager) -> bool:
        ...

    class EXT_Badges(AbstractStaticExtension):
        name = "badges"

        badge_count = manager_member(UserManager)(_badge_count)
        has_badges = manager_member(UserManager)(property(_has_badges))

When the registry registers the extension (after its dependencies), each
marked member is set on the manager class as an ordinary class attribute:
every manager instance reaches it as it reaches its own methods, at no
lookup cost. A name the manager class already answers (its own, or another
extension's) is refused with :class:`ManagerMemberConflict`; nothing is
replaced. :func:`remove_extension_members` takes an extension's members off
again.
"""

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

# Every installed member: (manager class, name) -> the extension that added it.
_INSTALLED: Dict[Tuple[type, str], str] = {}


class ManagerMemberConflict(Exception):
    """An extension's member names an attribute its manager already has."""


@dataclass(frozen=True)
class ManagerMember:
    """A method or property an extension adds to ``target``. ``name`` is
    None until :func:`declared_members` gives it the attribute's name."""

    target: type
    name: Optional[str]
    member: Any


def manager_member(
    target: type, name: Optional[str] = None
) -> Callable[[Any], ManagerMember]:
    """Declare a function or property as a member of ``target`` (a manager
    class), under ``name`` or the extension attribute it is assigned to."""

    def mark(member: Any) -> ManagerMember:
        function = member.fget if isinstance(member, property) else member
        if not callable(function):
            raise TypeError(
                f"manager_member takes a function or a property, not {member!r}"
            )
        return ManagerMember(target, name, member)

    return mark


def declared_members(extension_class: type) -> List[ManagerMember]:
    """The members ``extension_class`` declares, in its class body's order
    (its bases' first), each named by ``name=`` or its attribute."""
    found: Dict[str, ManagerMember] = {}
    for klass in reversed(extension_class.__mro__):
        for attribute, value in vars(klass).items():
            if isinstance(value, ManagerMember):
                found[attribute] = replace(value, name=value.name or attribute)
    return list(found.values())


def install_extension_members(extension_name: str, extension_class: type) -> None:
    """Set each member ``extension_class`` declares on its manager class.
    All or none: a conflict is found before any member is set."""
    members = [
        (m.target, str(m.name), m.member) for m in declared_members(extension_class)
    ]
    for target, name, _ in members:
        owner = _INSTALLED.get((target, name))
        if owner == extension_name:
            continue
        if owner is not None or hasattr(target, name):
            by = f"extension {owner!r}" if owner else "the class itself"
            raise ManagerMemberConflict(
                f"Extension {extension_name!r} adds {name!r} to "
                f"{target.__name__}, which {by} already answers"
            )
    for target, name, member in members:
        if (target, name) in _INSTALLED:
            continue
        setattr(target, name, member)
        _INSTALLED[(target, name)] = extension_name


def extension_members(target: type) -> Dict[str, str]:
    """The names extensions added to ``target``, each to its extension."""
    return {name: ext for (klass, name), ext in _INSTALLED.items() if klass is target}


def remove_extension_members(extension_name: str) -> None:
    """Take the members ``extension_name`` added off their manager classes."""
    for (target, name), owner in list(_INSTALLED.items()):
        if owner == extension_name:
            delattr(target, name)
            del _INSTALLED[(target, name)]

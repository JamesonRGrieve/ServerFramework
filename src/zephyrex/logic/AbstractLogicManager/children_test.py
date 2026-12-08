# SPDX-License-Identifier: AGPL-3.0-or-later
"""``child_manager`` builds a manager's child once, for the requester,
registry and target of the manager it is read from."""

from types import SimpleNamespace
from typing import Any, List

from zephyrex.logic.AbstractLogicManager import child_manager


class _Child:
    built: List[dict] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        _Child.built.append(kwargs)


class _Parent:
    plain = child_manager(lambda: _Child)
    scoped = child_manager(
        lambda: _Child, target_id="target_user_id", target_team_id=None, parent=True
    )
    unscoped = child_manager(lambda: _Child, target_id=None, target_team_id=None)

    def __init__(self) -> None:
        self.requester = SimpleNamespace(id="requester-1")
        self.model_registry = object()
        self.target_id = "target-1"
        self.target_user_id = "user-1"
        self.target_team_id = "team-1"


def test_the_child_acts_for_the_parents_requester_registry_and_target() -> None:
    parent = _Parent()

    child = parent.plain

    assert child.kwargs == {
        "requester_id": "requester-1",
        "model_registry": parent.model_registry,
        "target_id": "target-1",
        "target_team_id": "team-1",
    }


def test_the_parent_attributes_named_are_the_ones_passed_on() -> None:
    parent = _Parent()

    assert parent.scoped.kwargs == {
        "requester_id": "requester-1",
        "model_registry": parent.model_registry,
        "target_id": "user-1",
        "parent": parent,
    }
    assert set(parent.unscoped.kwargs) == {"requester_id", "model_registry"}


def test_the_child_is_built_once_per_parent() -> None:
    _Child.built.clear()
    one, two = _Parent(), _Parent()

    assert one.plain is one.plain
    assert one.plain is not two.plain
    assert len(_Child.built) == 2


def test_the_class_attribute_is_the_descriptor() -> None:
    assert isinstance(_Parent.plain, child_manager)


def test_a_real_manager_gets_its_children_once(server: Any) -> None:
    from zephyrex.lib.Environment import env
    from zephyrex.logic.BLL_Auth import TeamManager
    from zephyrex.logic.BLL_Auth.role import RoleManager

    teams = TeamManager(
        requester_id=env("ROOT_ID"),
        model_registry=server.app.state.model_registry,
    )

    roles = teams.roles

    assert isinstance(roles, RoleManager)
    assert roles is teams.roles
    assert roles.requester.id == teams.requester.id

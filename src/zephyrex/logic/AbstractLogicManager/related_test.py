# SPDX-License-Identifier: AGPL-3.0-or-later
"""A manager gives the manager of each record its model references, targeting
the one its own target names (SFO #74, #168)."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import (
    RoleManager,
    TeamManager,
    UserManager,
    UserTeamManager,
)
from zephyrex.testing.factories import create_team, create_user


@pytest.fixture
def member(server: Any, model_registry: Any) -> Any:
    """A user, their team, and the membership that joins them."""
    user = create_user(server)
    team = create_team(server, user.id)
    memberships = UserTeamManager.as_root(model_registry).list(
        user_id=user.id, team_id=team.id
    )
    return user, team, memberships[0]


def _memberships(registry: Any, requester_id: str, target_id: Any) -> Any:
    """Typed ``Any``: a type checker is not told of ``manager.team``."""
    return UserTeamManager(
        model_registry=registry, requester_id=requester_id, target_id=target_id
    )


def test_each_reference_gives_its_manager_and_target(
    model_registry: Any, member: Any
) -> None:
    user, team, membership = member
    manager = _memberships(model_registry, user.id, membership.id)

    assert isinstance(manager.related_manager("team"), TeamManager)
    assert isinstance(manager.related_manager("role"), RoleManager)
    assert isinstance(manager.related_manager("user"), UserManager)
    assert manager.team.target.id == team.id
    assert manager.team.requester.id == user.id


def test_it_is_built_once_per_target(model_registry: Any, member: Any) -> None:
    user, team, membership = member
    manager = _memberships(model_registry, user.id, membership.id)
    first = manager.team
    assert manager.team is first
    other = manager.related_manager("team", target_id=str(uuid.uuid4()))
    assert other is not first
    assert manager.team is first


def test_references_are_followed_one_after_another(
    model_registry: Any, member: Any
) -> None:
    """``created_by_user_id`` answers with the users' manager, whatever the
    field is called."""
    user, team, membership = member
    creator = _memberships(model_registry, env("ROOT_ID"), membership.id)
    found = creator.team.created_by_user
    assert isinstance(found, UserManager)
    assert (
        found.target_id
        == TeamManager.as_root(model_registry).get(id=team.id).created_by_user_id
    )


def test_without_a_target_the_related_manager_has_none(
    model_registry: Any, member: Any
) -> None:
    user, _, _ = member
    assert _memberships(model_registry, user.id, None).team.target_id is None


def test_a_target_the_requester_may_not_see_is_not_found(
    server: Any, model_registry: Any, member: Any
) -> None:
    _, _, membership = member
    stranger = create_user(server)
    manager = _memberships(model_registry, stranger.id, membership.id)
    with pytest.raises(HTTPException) as refused:
        manager.team
    assert refused.value.status_code == 404


def test_reads_stay_live_only_through_a_relation(
    model_registry: Any, member: Any
) -> None:
    _, _, membership = member
    manager = UserTeamManager.trusted(model_registry, target_id=membership.id)
    assert manager.team._live_only is True


def test_an_unknown_name_is_an_attribute_error(
    model_registry: Any, member: Any
) -> None:
    user, _, membership = member
    manager = _memberships(model_registry, user.id, membership.id)
    assert not hasattr(manager, "nonsense")
    with pytest.raises(AttributeError, match="role, team"):
        manager.related_manager("nonsense")


def test_an_external_manager_has_no_references(model_registry: Any) -> None:
    """Its ``DB`` is an API client, not a table."""
    manager = UserManager.as_root(model_registry)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(UserManager, "DB", property(lambda self: object()))
        assert not hasattr(manager, "created_by_user")


def test_a_manager_without_a_requester_keeps_its_own_error() -> None:
    """``requester`` raises AttributeError by design; the lookup of related
    managers must not replace what it says."""
    manager = UserTeamManager()
    with pytest.raises(AttributeError, match="no authenticated requester"):
        manager.requester
    assert not hasattr(manager, "team")

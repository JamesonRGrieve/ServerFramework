# SPDX-License-Identifier: AGPL-3.0-or-later
"""A grant or invitation reaches only an account its giver can see: someone in
a shared live team, themselves, or anyone for ROOT and SYSTEM. Anyone else,
and an id that names no one, is 404 alike."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import root_update
from zephyrex.logic.UserVisibility import (
    USER_NOT_FOUND,
    active_user,
    require_visible_user,
    visible_user,
)
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


@pytest.fixture
def people(server: Any) -> Any:
    giver, teammate, stranger = (create_user(server) for _ in range(3))
    team = create_team(server, giver.id, name=f"Visible {uuid.uuid4().hex[:8]}")
    add_user_to_team(server, teammate.id, team.id, env("USER_ROLE_ID"))
    return giver, teammate, stranger


def test_a_teammate_and_oneself_are_visible(model_registry: Any, people: Any) -> None:
    giver, teammate, _ = people
    assert visible_user(model_registry, giver.id, teammate.id)
    assert visible_user(model_registry, teammate.id, giver.id)
    assert visible_user(model_registry, giver.id, giver.id)
    require_visible_user(model_registry, giver.id, teammate.id)


def test_a_disabled_account_is_not_active(server: Any, model_registry: Any) -> None:
    user = create_user(server)
    assert active_user(model_registry, user.id)
    root_update(UserModel, model_registry, user.id, active=False)
    assert not active_user(model_registry, user.id)
    assert not active_user(model_registry, str(uuid.uuid4()))


def test_a_stranger_is_not(model_registry: Any, people: Any) -> None:
    giver, _, stranger = people
    assert not visible_user(model_registry, giver.id, stranger.id)
    with pytest.raises(HTTPException) as refused:
        require_visible_user(model_registry, giver.id, stranger.id)
    assert refused.value.status_code == 404
    assert refused.value.detail == USER_NOT_FOUND


# A fixed id, not uuid4(): xdist workers must collect the same test ids.
NOBODY = "00000000-0000-4000-8000-00000000dead"


@pytest.mark.parametrize("user_id", [NOBODY, "", "   ", None, 42])
def test_no_one_and_nonsense_are_not_found(
    model_registry: Any, people: Any, user_id: Any
) -> None:
    giver, _, _ = people
    assert not visible_user(model_registry, giver.id, user_id)
    with pytest.raises(HTTPException) as refused:
        require_visible_user(model_registry, giver.id, user_id, detail="Nobody")
    assert (refused.value.status_code, refused.value.detail) == (404, "Nobody")


def test_root_and_system_see_everyone(model_registry: Any, people: Any) -> None:
    _, _, stranger = people
    for server_side in (env("ROOT_ID"), env("SYSTEM_ID")):
        assert visible_user(model_registry, server_side, stranger.id)


# An extension's own relation widens the rule (Cule, operator 2026-12-22):
# partners linked through their person records, not a team, may name each
# other.

RELATED = "visibility_rule_test"


@pytest.fixture
def related_rule(model_registry: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A rule relating the pairs it holds, registered for an extension this
    app counts as loaded; removed afterwards."""
    from zephyrex.logic import UserVisibility

    pairs: set = set()
    loaded = model_registry.loaded_extension_names()
    monkeypatch.setattr(
        model_registry, "loaded_extension_names", lambda: loaded | {RELATED}
    )
    monkeypatch.setitem(
        UserVisibility._RULES,
        RELATED,
        lambda registry, requester_id, user_id: (requester_id, user_id) in pairs,
    )
    return pairs


def test_an_extension_can_relate_an_account(
    model_registry: Any, people: Any, related_rule: Any
) -> None:
    giver, _, stranger = people
    related_rule.add((giver.id, stranger.id))
    assert visible_user(model_registry, giver.id, stranger.id)
    require_visible_user(model_registry, giver.id, stranger.id)
    # The relation is the rule's: one way only here, so not the other way.
    assert not visible_user(model_registry, stranger.id, giver.id)


def test_everyone_else_is_still_not_found(
    model_registry: Any, people: Any, related_rule: Any
) -> None:
    giver, _, stranger = people
    with pytest.raises(HTTPException) as refused:
        require_visible_user(model_registry, giver.id, stranger.id)
    assert refused.value.status_code == 404


def test_a_rule_never_reveals_an_account_that_does_not_exist(
    model_registry: Any, people: Any, related_rule: Any
) -> None:
    giver, _, _ = people
    related_rule.add((giver.id, NOBODY))
    assert not visible_user(model_registry, giver.id, NOBODY)


def test_a_rule_of_an_extension_the_app_did_not_load_counts_for_nothing(
    model_registry: Any, people: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zephyrex.logic import UserVisibility

    giver, _, stranger = people
    monkeypatch.setitem(UserVisibility._RULES, "not_loaded_here", lambda *a: True)
    assert not visible_user(model_registry, giver.id, stranger.id)


def test_a_failing_rule_relates_no_one(
    model_registry: Any, people: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zephyrex.logic import UserVisibility

    def broken(*args: Any) -> bool:
        raise RuntimeError("relation lookup failed")

    giver, _, stranger = people
    loaded = model_registry.loaded_extension_names()
    monkeypatch.setattr(
        model_registry, "loaded_extension_names", lambda: loaded | {RELATED}
    )
    monkeypatch.setitem(UserVisibility._RULES, RELATED, broken)
    assert not visible_user(model_registry, giver.id, stranger.id)


def test_registering_a_rule_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    from zephyrex.logic import UserVisibility

    def rule(*args: Any) -> bool:
        return False

    monkeypatch.setattr(UserVisibility, "_RULES", {})
    UserVisibility.register_user_visibility(RELATED, rule)
    assert UserVisibility.registered_user_visibility() == {RELATED: rule}

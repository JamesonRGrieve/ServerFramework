# SPDX-License-Identifier: AGPL-3.0-or-later
"""A grant or invitation reaches only an account its giver can see: someone in
a shared live team, themselves, or anyone for ROOT and SYSTEM. Anyone else,
and an id that names no one, is 404 alike."""

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.UserVisibility import (
    USER_NOT_FOUND,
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

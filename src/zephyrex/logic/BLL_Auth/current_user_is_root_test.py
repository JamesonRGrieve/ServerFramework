# SPDX-License-Identifier: AGPL-3.0-or-later
"""GET /v1/user says whether the requester is the ROOT_ID account
(``is_root``), so a client can hide root-only pages. Root is an account, not
a team role, so nothing else in the profile tells the client."""

from typing import Any

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserManager


def _profile(server: Any, user: Any) -> Any:
    response = server.get("/v1/user", headers={"Authorization": f"Bearer {user.jwt}"})
    assert response.status_code == 200, response.text
    return response.json()["user"]


def test_an_ordinary_user_is_told_they_are_not_root(server: Any, user_b: Any) -> None:
    assert _profile(server, user_b)["is_root"] is False


def test_the_root_account_is_told_it_is_root(server: Any) -> None:
    manager = UserManager(
        requester_id=env("ROOT_ID"),
        model_registry=server.app.state.model_registry,
    )
    assert manager.get_current_user()["is_root"] is True


def test_a_field_selection_without_is_root_leaves_it_out(server: Any) -> None:
    manager = UserManager(
        requester_id=env("ROOT_ID"),
        model_registry=server.app.state.model_registry,
    )
    profile = manager.get_current_user(fields=["id", "email"])
    assert "is_root" not in profile
    assert manager.get_current_user(fields=["id", "is_root"])["is_root"] is True

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model the server alone writes (``server_written = True``) refuses every
write to anyone but ROOT and SYSTEM, at the table layer: create, update and
delete, whatever code path calls them. Reads are unchanged: who sees a row
is decided as for any model (finding 11b).

``system = True`` refuses the same writes but also hides the table from
every user; a roll-up such as billing's cost summaries is its tenant's to
read and the server's alone to write, which is what this flag says."""

from __future__ import annotations

import uuid
from typing import Any, Iterator

import pytest
from fastapi import HTTPException

from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.pydantic2.sqlalchemy.builder import PERMISSION_CLASS_ATTRIBUTES
from zephyrex.testing.factories import create_user


@pytest.fixture
def teams(model_registry: Any) -> Any:
    return TeamModel.DB(model_registry.DB.manager.Base)


@pytest.fixture
def server_written(teams: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The teams table, declared server-written for the test."""
    monkeypatch.setattr(teams, "server_written", True, raising=False)
    yield


def _refused(action: Any) -> str:
    with pytest.raises(HTTPException) as refused:
        action()
    assert refused.value.status_code == 403, refused.value.detail
    return str(refused.value.detail)


def _team(teams: Any, model_registry: Any, requester_id: str) -> Any:
    return teams.create(
        requester_id=requester_id,
        model_registry=model_registry,
        return_type="dict",
        name=f"sw-{uuid.uuid4().hex[:8]}",
    )


def test_the_flag_reaches_the_table_class() -> None:
    assert "server_written" in PERMISSION_CLASS_ATTRIBUTES


def test_a_user_creates_nothing(server, model_registry, teams) -> None:
    user = create_user(server)
    before = _team(teams, model_registry, user.id)  # allowed while unflagged
    assert before["id"]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(teams, "server_written", True, raising=False)
        detail = _refused(lambda: _team(teams, model_registry, user.id))

    assert "Only system users can create" in detail


@pytest.mark.usefixtures("server_written")
@pytest.mark.parametrize("framework", ["ROOT_ID", "SYSTEM_ID"])
def test_root_and_system_write(server, model_registry, teams, framework) -> None:
    made = _team(teams, model_registry, env(framework))
    teams.update(
        requester_id=env(framework),
        model_registry=model_registry,
        id=made["id"],
        new_properties={"name": f"sw-{uuid.uuid4().hex[:8]}"},
    )
    teams.delete(
        requester_id=env(framework), model_registry=model_registry, id=made["id"]
    )


def test_a_user_changes_and_removes_none_of_their_own(
    server, model_registry, teams
) -> None:
    user = create_user(server)
    mine = _team(teams, model_registry, user.id)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(teams, "server_written", True, raising=False)
        changed = _refused(
            lambda: teams.update(
                requester_id=user.id,
                model_registry=model_registry,
                id=mine["id"],
                new_properties={"name": "renamed"},
            )
        )
        removed = _refused(
            lambda: teams.delete(
                requester_id=user.id, model_registry=model_registry, id=mine["id"]
            )
        )
        # Reads are unchanged: the row is still the user's to see.
        seen = teams.get(
            requester_id=user.id,
            model_registry=model_registry,
            return_type="dict",
            id=mine["id"],
        )

    assert "Only system users can modify" in changed
    assert "Only system users can delete" in removed
    assert seen["name"] == mine["name"]

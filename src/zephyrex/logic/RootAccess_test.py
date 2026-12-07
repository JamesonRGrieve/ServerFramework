# SPDX-License-Identifier: AGPL-3.0-or-later
"""Server-side access as ROOT never returns a tombstone (ROOT's own reads
are audit reads, which do), and a row created for someone records them."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.logic.RootAccess import (
    create_as,
    db_for,
    live_row,
    live_rows,
    root_delete,
    root_id,
    root_update,
)
from zephyrex.testing.factories import create_user


def _team(model_registry: Any, owner_id: str, tag: str) -> Any:
    return create_as(
        TeamModel, model_registry, owner_id, name=f"{tag}-{uuid.uuid4().hex[:8]}"
    )


def test_create_as_records_the_given_requester(
    server: Any, model_registry: Any
) -> None:
    owner = create_user(server)
    team = _team(model_registry, owner.id, "created-as")
    assert team.created_by_user_id == owner.id
    assert isinstance(team, TeamModel)


def test_live_rows_never_return_a_tombstone(server: Any, model_registry: Any) -> None:
    owner = create_user(server)
    kept = _team(model_registry, owner.id, "kept")
    gone = _team(model_registry, owner.id, "gone")
    Team = db_for(TeamModel, model_registry)
    both = Team.id.in_([kept.id, gone.id])

    assert root_delete(TeamModel, model_registry, Team.id == gone.id) == 1

    assert [row.id for row in live_rows(TeamModel, model_registry, both)] == [kept.id]
    assert live_row(TeamModel, model_registry, Team.id == gone.id) is None
    assert live_row(TeamModel, model_registry, Team.id == kept.id).id == kept.id  # type: ignore[union-attr]
    # Asked for, ROOT's read still shows the tombstone.
    audit = Team.list(
        requester_id=root_id(),
        model_registry=model_registry,
        filters=[both],
        include_deleted=True,
    )
    assert {row["id"] for row in audit} == {kept.id, gone.id}
    # Deleting again finds nothing live.
    assert root_delete(TeamModel, model_registry, Team.id == gone.id) == 0


def test_root_update_writes_a_live_row_and_refuses_a_deleted_one(
    server: Any, model_registry: Any
) -> None:
    owner = create_user(server)
    team = _team(model_registry, owner.id, "update")
    Team = db_for(TeamModel, model_registry)
    updated = root_update(TeamModel, model_registry, team.id, description="by root")
    assert updated.description == "by root"
    root_delete(TeamModel, model_registry, Team.id == team.id)
    with pytest.raises(HTTPException) as refused:
        root_update(TeamModel, model_registry, team.id, description="ghost")
    assert refused.value.status_code == 404


def test_root_delete_refuses_to_delete_everything(model_registry: Any) -> None:
    with pytest.raises(ValueError):
        root_delete(TeamModel, model_registry)


def test_where_builds_the_filters_from_the_database_class(
    server: Any, model_registry: Any
) -> None:
    owner = create_user(server)
    kept = _team(model_registry, owner.id, "where")
    gone = _team(model_registry, owner.id, "where-gone")
    ids = [kept.id, gone.id]
    root_delete(TeamModel, model_registry, where=lambda db: [db.id == gone.id])

    alone = live_rows(TeamModel, model_registry, where=lambda db: [db.id.in_(ids)])
    assert [row.id for row in alone] == [kept.id]  # never the tombstone
    found = live_row(TeamModel, model_registry, where=lambda db: [db.id == kept.id])
    assert found is not None and found.id == kept.id
    assert (
        live_row(TeamModel, model_registry, where=lambda db: [db.id == gone.id]) is None
    )


def test_where_combines_with_positional_filters(
    server: Any, model_registry: Any
) -> None:
    owner = create_user(server)
    first = _team(model_registry, owner.id, "combined-a")
    second = _team(model_registry, owner.id, "combined-b")
    Team = db_for(TeamModel, model_registry)
    both = Team.id.in_([first.id, second.id])
    found = live_rows(
        TeamModel, model_registry, both, where=lambda db: [db.id == second.id]
    )
    assert [row.id for row in found] == [second.id]


def test_root_delete_refuses_a_where_that_builds_nothing(model_registry: Any) -> None:
    with pytest.raises(ValueError):
        root_delete(TeamModel, model_registry, where=lambda db: [])

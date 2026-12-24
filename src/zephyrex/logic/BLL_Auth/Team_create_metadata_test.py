# SPDX-License-Identifier: AGPL-3.0-or-later
"""A team made with metadata fields is made whole, or not at all.

TeamManager.create writes fields beyond the team's model as the team's
metadata, as the creator. It wrote them before the creator's admin
membership, so under finding 12 (a record naming a team is made by a live
member of it) every team created with a metadata field was refused. The
membership now comes first and the metadata stays the creator's own, so the
creator can change it. Team, membership and metadata are one unit: if the
metadata cannot be written, no team and no membership are left."""

import uuid
from typing import Any

import pytest

from zephyrex.extensions.metadata.BLL_Metadata import MetadataModel
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import TeamManager, TeamModel, UserTeamModel
from zephyrex.logic.BLL_Auth._shared import _metadata_hooks
from zephyrex.testing.factories import create_user


def _live(model_registry: Any, model: Any, **match: Any) -> Any:
    return model.DB(model_registry.DB.manager.Base).list(
        requester_id=env("ROOT_ID"), model_registry=model_registry, **match
    )


def test_a_team_made_with_metadata_is_created(server, model_registry):
    creator = create_user(server)
    name = f"meta {uuid.uuid4().hex[:8]}"

    made = server.post(
        "/v1/team",
        json={"team": {"name": name, "colour": "teal"}},
        headers={"Authorization": f"Bearer {creator.jwt}"},
    )

    assert made.status_code == 201, made.text
    team_id = made.json()["team"]["id"]
    rows = _live(model_registry, MetadataModel, team_id=team_id, key="colour")
    assert [row["value"] for row in rows] == ["teal"]


def test_every_declared_field_is_the_teams_and_the_rest_is_metadata(
    server, model_registry
):
    """ServerFrameworkOld#8: the fields a team takes include its mixins'
    (name, parent, image), which a class's own __annotations__ leaves out.
    Each lands on the team; only an undeclared key becomes metadata."""
    assert {"name", "parent_id", "image_url", "description"} <= set(
        TeamModel.Create.model_fields
    )
    assert {"name", "parent_id", "image_url", "description"} <= set(
        TeamModel.Update.model_fields
    )
    creator = create_user(server)
    made = server.post(
        "/v1/team",
        json={
            "team": {
                "name": f"fields {uuid.uuid4().hex[:8]}",
                "image_url": "https://example.com/t.png",
                "description": "declared",
                "colour": "teal",
            }
        },
        headers={"Authorization": f"Bearer {creator.jwt}"},
    )
    assert made.status_code == 201, made.text
    team = made.json()["team"]
    assert team["image_url"] == "https://example.com/t.png"
    assert team["description"] == "declared"
    keys = {
        row["key"] for row in _live(model_registry, MetadataModel, team_id=team["id"])
    }
    assert keys == {"colour"}


def test_the_creator_changes_the_teams_metadata(server, model_registry):
    creator = create_user(server)
    made = server.post(
        "/v1/team",
        json={"team": {"name": f"meta {uuid.uuid4().hex[:8]}", "colour": "teal"}},
        headers={"Authorization": f"Bearer {creator.jwt}"},
    )
    assert made.status_code == 201, made.text
    team_id = made.json()["team"]["id"]
    row = _live(model_registry, MetadataModel, team_id=team_id, key="colour")[0]

    MetadataModel.DB(model_registry.DB.manager.Base).update(
        requester_id=creator.id,
        model_registry=model_registry,
        id=row["id"],
        new_properties={"value": "amber"},
    )

    rows = _live(model_registry, MetadataModel, team_id=team_id, key="colour")
    assert [r["value"] for r in rows] == ["amber"]


def test_a_failed_metadata_write_leaves_no_team(server, model_registry, monkeypatch):
    creator = create_user(server)
    name = f"meta {uuid.uuid4().hex[:8]}"

    class _Failing:
        def create(self, **kwargs: Any) -> Any:
            raise RuntimeError("metadata store unavailable")

    monkeypatch.setitem(
        _metadata_hooks, "team_manager_factory", lambda **kwargs: _Failing()
    )

    with pytest.raises(Exception):
        TeamManager(requester_id=creator.id, model_registry=model_registry).create(
            name=name, colour="teal"
        )

    assert _live(model_registry, TeamModel, name=name) == []
    assert _live(model_registry, UserTeamModel, user_id=creator.id) == []

    # The unit of work rolled the team and the membership back; nothing
    # stands in the way: the same team is made once the metadata can be
    # written.
    monkeypatch.undo()
    remade = TeamManager(requester_id=creator.id, model_registry=model_registry).create(
        name=name, colour="teal"
    )
    assert [str(t["id"]) for t in _live(model_registry, TeamModel, name=name)] == [
        str(remade.id)
    ]
    rows = _live(model_registry, MetadataModel, team_id=remade.id, key="colour")
    assert [row["value"] for row in rows] == ["teal"]

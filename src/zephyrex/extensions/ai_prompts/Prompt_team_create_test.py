# SPDX-License-Identifier: AGPL-3.0-or-later
"""Creating a record that names a team takes a live membership of that team
(finding 12).

A prompt carries an optional ``team_id`` and no create rule of its own, like
chains, books, conversations, social publications, agents and projects. The
create check took ``team_id`` as a parameter and never looked at it, so any
signed-in user could create a record in any team, and move one there. Now a
create naming a team, or an update that moves a record into one, needs a
live membership of exactly that team: not of its sub-team or parent team.
ROOT and SYSTEM are exempt."""

import uuid
from typing import Any, Callable

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import PromptManager, PromptModel
from zephyrex.extensions.ai_prompts.EXT_AI_Prompts import EXT_AI_Prompts
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


def _refused(action: Callable[[], Any]) -> None:
    with pytest.raises(HTTPException) as refused:
        action()
    assert refused.value.status_code in (403, 404)


class TestTeamRecordCreate(ExtensionServerMixin):
    extension_class = EXT_AI_Prompts

    def _teams(self, server: Any) -> Any:
        """Team T, its parent P and its sub-team S, each with a plain member."""
        owner = create_user(server)
        tag = uuid.uuid4().hex[:8]
        parent = create_team(server, owner.id, name=f"parent {tag}")
        team = create_team(server, owner.id, name=f"team {tag}", parent_id=parent.id)
        sub = create_team(server, owner.id, name=f"sub {tag}", parent_id=team.id)
        members = {}
        for name, which in (("member", team), ("parent_member", parent)):
            user = create_user(server)
            add_user_to_team(server, user.id, which.id, env("USER_ROLE_ID"))
            members[name] = user
        sub_member = create_user(server)
        add_user_to_team(server, sub_member.id, sub.id, env("USER_ROLE_ID"))
        members["sub_member"] = sub_member
        members["outsider"] = create_user(server)
        return team, members

    def _prompts(self, model_registry: Any, requester_id: str) -> PromptManager:
        return PromptManager(requester_id=requester_id, model_registry=model_registry)

    def _create(self, model_registry: Any, requester_id: str, team_id: str) -> Any:
        return self._prompts(model_registry, requester_id).create(
            name=f"p {uuid.uuid4().hex[:6]}", content="hello", team_id=team_id
        )

    @pytest.mark.parametrize("who", ["outsider", "sub_member", "parent_member"])
    def test_a_non_member_cannot_create_in_the_team(self, server, model_registry, who):
        team, members = self._teams(server)
        _refused(lambda: self._create(model_registry, members[who].id, team.id))

    def test_moving_within_the_same_team_is_not_a_move(self, server, model_registry):
        team, members = self._teams(server)
        member = members["member"].id
        made = self._create(model_registry, member, team.id)
        PromptDB = PromptModel.DB(model_registry.DB.manager.Base)
        PromptDB.update(
            requester_id=member,
            model_registry=model_registry,
            id=made.id,
            new_properties={"team_id": team.id, "name": "renamed"},
        )

    def test_a_live_member_creates_in_the_team(self, server, model_registry):
        team, members = self._teams(server)
        made = self._create(model_registry, members["member"].id, team.id)
        assert str(made.team_id) == str(team.id)

    @pytest.mark.parametrize("framework", ["ROOT_ID", "SYSTEM_ID"])
    def test_root_and_system_create_in_any_team(
        self, server, model_registry, framework
    ):
        team, _ = self._teams(server)
        made = self._create(model_registry, env(framework), team.id)
        assert str(made.team_id) == str(team.id)

    def test_a_non_member_cannot_move_their_record_into_the_team(
        self, server, model_registry
    ):
        team, members = self._teams(server)
        outsider = members["outsider"].id
        mine = self._prompts(model_registry, outsider).create(
            name=f"p {uuid.uuid4().hex[:6]}", content="hello"
        )
        # A prompt's Update schema has no team_id; the rule is the table
        # layer's, which every model with a movable team_id goes through.
        PromptDB = PromptModel.DB(model_registry.DB.manager.Base)
        _refused(
            lambda: PromptDB.update(
                requester_id=outsider,
                model_registry=model_registry,
                id=mine.id,
                new_properties={"team_id": team.id},
            )
        )

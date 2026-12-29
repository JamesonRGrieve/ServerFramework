# SPDX-License-Identifier: AGPL-3.0-or-later
"""A team rules an extension off, on or up to each user, and its agents'
tools follow. Rules and choices are made over HTTP."""

import uuid
from typing import Any, Dict, List, Tuple

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.AgentTurnExecutor import ensure_ability
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentAbilityManager,
    AgentManager,
)
from zephyrex.extensions.ai_agents.BLL_AI_ExtensionRules import switched_off
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Extensions import ExtensionManager
from zephyrex.testing.factories import (
    add_user_to_team,
    create_team,
    create_user,
    current_if_match,
)

TEAM_RULES = "/v1/team-extension"
CHOICES = "/v1/user-extension"
TOOL = "list_agents"


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def saving(server: Any, user: Any, path: str) -> Dict[str, str]:
    """``user``'s headers to change the record at ``path`` as they read it."""
    return {**auth(user), **current_if_match(server, path, auth(user))}


class TestExtensionRules(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    @pytest.fixture
    def people(self, server: Any) -> Tuple[Any, Any, Any]:
        """A team, its admin and a plain member."""
        admin, member = create_user(server), create_user(server)
        team = create_team(server, admin.id, name=f"Team {uuid.uuid4()}")
        add_user_to_team(server, member.id, team.id, env("USER_ROLE_ID"))
        return team, admin, member

    def _extension(self, model_registry: Any, name: str = "ai_agents") -> str:
        ensure_ability(model_registry, TOOL)
        [found] = ExtensionManager.as_system(model_registry).list(name=name)
        return str(found.id)

    def _agent(self, user: Any, model_registry: Any, **fields: Any) -> Any:
        agent = AgentManager(
            requester_id=user.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}", **fields)
        AgentAbilityManager(requester_id=user.id, model_registry=model_registry).create(
            agent_id=agent.id, ability_id=ensure_ability(model_registry, TOOL)
        )
        return agent

    def _tools(self, server: Any, user: Any, agent: Any) -> List[str]:
        shown = server.get(f"/v1/agent/{agent.id}/abilities", headers=auth(user))
        assert shown.status_code == 200, shown.text
        return [ability["name"] for ability in shown.json()["abilities"]]

    def _rule(
        self, server: Any, user: Any, team: Any, extension: str, rule: str
    ) -> Any:
        return server.post(
            TEAM_RULES,
            json={
                "team_extension": {
                    "team_id": team.id,
                    "extension_id": extension,
                    "rule": rule,
                }
            },
            headers=auth(user),
        )

    def _choose(self, server: Any, user: Any, extension: str, enabled: bool) -> Any:
        return server.post(
            CHOICES,
            json={
                "user_extension": {
                    "user_id": user.id,
                    "extension_id": extension,
                    "enabled": enabled,
                }
            },
            headers=auth(user),
        )

    def test_the_teams_rule_then_the_users_choice(self, server, people, model_registry):
        team, admin, member = people
        extension = self._extension(model_registry)
        agent = self._agent(member, model_registry, team_id=team.id)
        own = self._agent(member, model_registry)
        assert self._tools(server, member, agent) == [TOOL]

        made = self._rule(server, admin, team, extension, "off")
        assert made.status_code == 201, made.text
        rule_id = made.json()["team_extension"]["id"]
        assert self._tools(server, member, agent) == []
        # The rule is the team's: the member's own agent isn't its.
        assert self._tools(server, member, own) == [TOOL]

        chosen = self._choose(server, member, extension, False)
        assert chosen.status_code == 201, chosen.text
        assert self._tools(server, member, own) == []

        for rule, tools in (("on", [TOOL]), ("user", []), ("off", [])):
            path = f"{TEAM_RULES}/{rule_id}"
            changed = server.put(
                path,
                json={"team_extension": {"rule": rule}},
                headers=saving(server, admin, path),
            )
            assert changed.status_code == 200, changed.text
            assert self._tools(server, member, agent) == tools, rule

    def test_a_turn_is_not_offered_what_is_off(self, server, people, model_registry):
        team, admin, member = people
        agent = self._agent(member, model_registry, team_id=team.id)
        grants = AgentAbilityManager(
            requester_id=member.id, model_registry=model_registry
        )
        assert [grant.name for grant in grants.usable(agent)] == [TOOL]
        self._rule(server, admin, team, self._extension(model_registry), "off")
        assert grants.usable(agent) == []
        # Still granted: switching it on again gives it back.
        assert [grant.name for grant in grants.grants(agent.id)] == [TOOL]

    def test_only_a_team_admin_rules_and_members_read(
        self, server, people, model_registry
    ):
        team, admin, member = people
        extension = self._extension(model_registry)
        outsider = create_user(server)
        for user in (member, outsider):
            refused = self._rule(server, user, team, extension, "off")
            assert refused.status_code == 403, refused.text
        made = self._rule(server, admin, team, extension, "off")
        path = f"{TEAM_RULES}/{made.json()['team_extension']['id']}"
        assert server.get(path, headers=auth(member)).status_code == 200
        assert server.get(path, headers=auth(outsider)).status_code == 404
        changed = server.put(
            path,
            json={"team_extension": {"rule": "on"}},
            headers=saving(server, member, path),
        )
        assert changed.status_code == 403, changed.text
        refused = server.delete(path, headers=saving(server, member, path))
        assert refused.status_code == 403, refused.text
        assert switched_off(model_registry, team.id, member.id) == {"ai_agents"}
        removed = server.delete(path, headers=saving(server, admin, path))
        assert removed.status_code == 204, removed.text
        assert switched_off(model_registry, team.id, member.id) == set()

    def test_a_user_chooses_for_themselves_only(self, server, people, model_registry):
        _, admin, member = people
        refused = server.post(
            CHOICES,
            json={
                "user_extension": {
                    "user_id": member.id,
                    "extension_id": self._extension(model_registry),
                    "enabled": False,
                }
            },
            headers=auth(admin),
        )
        assert refused.status_code == 403, refused.text
        assert switched_off(model_registry, None, member.id) == set()

    def test_one_rule_and_one_choice_per_extension(
        self, server, people, model_registry
    ):
        team, admin, _ = people
        extension = self._extension(model_registry)
        assert self._rule(server, admin, team, extension, "on").status_code == 201
        assert self._rule(server, admin, team, extension, "off").status_code == 409
        assert self._choose(server, admin, extension, True).status_code == 201
        assert self._choose(server, admin, extension, False).status_code == 409
        missing = str(uuid.uuid4())
        assert self._rule(server, admin, team, missing, "off").status_code == 404
        assert self._choose(server, admin, missing, False).status_code == 404

    def test_an_unknown_rule_is_refused(self, server, people, model_registry):
        team, admin, _ = people
        refused = self._rule(
            server, admin, team, self._extension(model_registry), "sometimes"
        )
        assert refused.status_code == 422, refused.text

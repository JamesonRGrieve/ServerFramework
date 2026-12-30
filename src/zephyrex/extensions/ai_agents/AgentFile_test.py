# SPDX-License-Identifier: AGPL-3.0-or-later
"""Copying an agent, saving it as a file and loading one: what comes along,
that nothing the requester can't read does, and that a file grants nothing."""

import json
import uuid
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.ai_agents.AgentTurnExecutor import ensure_ability
from zephyrex.extensions.ai_agents.AI_Agents_access_test import AgentServer, auth
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentAbilityManager,
    AgentContextPromptManager,
    AgentManager,
    AgentMemoryManager,
    InvocationTriggerManager,
    ProviderInstanceAgentAbilityManager,
    ProviderInstanceAgentManager,
)
from zephyrex.extensions.ai_agents.ServerAuthorityGrant_test import (
    PROBE_EXTENSION,
    SERVER_PROBE,
    USER_PROBE,
    probes,
)
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import (
    MAX_PROMPT_CHARACTERS,
    PromptManager,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Extensions import AbilityManager
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderManager,
    RotationManager,
)
from zephyrex.testing.factories import add_user_to_team, create_user

__all__ = ["probes"]  # the fixture

IMPORT = "/v1/agent/import"
FILE: Dict[str, Any] = {
    "format": "zephyrex.agent",
    "version": 1,
    "agent": {"name": "Helper", "keeps_tags": True, "rotation": "Fast models"},
    "context_prompts": [
        {"name": "Tone", "description": "How it talks", "content": "Be kind."},
        {"name": "Limits", "content": "Never guess."},
    ],
    "context_prompts_left_out": 1,
    "tools": [{"extension": "ai_agents", "name": "list_agents"}],
}


class TestAgentFile(AgentServer):
    @pytest.fixture
    def teammate(self, server, team_a):
        """Someone who may see team A's agents, and not change them."""
        user = create_user(server)
        add_user_to_team(server, user.id, team_a.id, env("USER_ROLE_ID"))
        return user

    def _prompt(self, user, agent, model_registry, content, **fields) -> Any:
        prompt = self._m(PromptManager, user, model_registry).create(
            name=f"Prompt {uuid.uuid4()}", content=content, **fields
        )
        self._m(AgentContextPromptManager, user, model_registry).create(
            agent_id=agent.id, prompt_id=prompt.id
        )
        return prompt

    def _rotation(self, user, model_registry, **fields) -> Any:
        return self._m(RotationManager, user, model_registry).create(
            name=f"Rotation {uuid.uuid4()}", **fields
        )

    def _instance(self, user, model_registry, **fields) -> Any:
        provider = self._m(ProviderManager, env("ROOT_ID"), model_registry).create(
            name=f"provider_{uuid.uuid4().hex[:8]}", friendly_name="Test provider"
        )
        return self._m(ProviderInstanceManager, user, model_registry).create(
            name=f"Instance {uuid.uuid4()}", provider_id=provider.id, **fields
        )

    def _link(self, user, agent, instance, model_registry, enabled=True) -> None:
        self._m(ProviderInstanceAgentManager, user, model_registry).create(
            agent_id=agent.id, provider_instance_id=instance.id, enabled=enabled
        )

    def _grant(
        self, user, agent, model_registry, name, extension="ai_agents", **fields
    ) -> None:
        self._m(AgentAbilityManager, user, model_registry).create(
            agent_id=agent.id,
            ability_id=ensure_ability(model_registry, name, extension),
            **fields,
        )

    def _clone(self, server, user, agent) -> Dict[str, Any]:
        response = server.post(f"/v1/agent/{agent.id}/clone", headers=auth(user))
        assert response.status_code == 201, response.text
        copied: Dict[str, Any] = response.json()
        return copied

    def _export(self, server, user, agent) -> Dict[str, Any]:
        response = server.get(f"/v1/agent/{agent.id}/export", headers=auth(user))
        assert response.status_code == 200, response.text
        file: Dict[str, Any] = response.json()
        return file

    def _of(self, manager_class, user, agent_id, model_registry) -> List[Any]:
        found: List[Any] = self._m(manager_class, user, model_registry).list(
            agent_id=agent_id
        )
        return found

    def test_a_clone_is_set_up_as_the_original(self, server, admin_a, model_registry):
        rotation = self._rotation(admin_a, model_registry)
        agent = self._agent(
            admin_a,
            model_registry,
            rotation_id=rotation.id,
            image_url="https://example.com/a.png",
            keeps_tags=True,
        )
        for text in ("first", "second", "third"):
            self._prompt(admin_a, agent, model_registry, text)
        self._grant(admin_a, agent, model_registry, "list_agents")
        self._grant(admin_a, agent, model_registry, "list_tasks", enabled=False)
        copied = self._clone(server, admin_a, agent)
        made = copied["agent"]
        assert made["id"] != agent.id
        assert made["name"] == f"{agent.name} (copy)"
        assert (made["user_id"], made["team_id"]) == (admin_a.id, None)
        assert made["rotation_id"] == rotation.id
        assert made["image_url"] == "https://example.com/a.png"
        assert made["keeps_tags"] is True
        contents = self._m(AgentContextPromptManager, admin_a, model_registry).contents
        assert contents(made["id"]) == ["first", "second", "third"]
        held = self._of(AgentAbilityManager, admin_a, agent.id, model_registry)
        got = self._of(AgentAbilityManager, admin_a, made["id"], model_registry)
        assert len(got) == 2
        assert {(g.ability_id, g.enabled) for g in got} == {
            (g.ability_id, g.enabled) for g in held
        }
        left_out = copied["left_out"]
        assert left_out["tools"] == []
        assert (left_out["context_prompts"], left_out["rotation"]) == (0, False)
        assert left_out["provider_instances"] == 0

    def test_a_clone_has_no_memories_or_triggers(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        self._m(AgentMemoryManager, admin_a, model_registry).create(
            agent_id=agent.id, key="secret", content="told in private"
        )
        self._m(InvocationTriggerManager, admin_a, model_registry).create(
            agent_id=agent.id, invocation_type="timer", interval_seconds=60
        )
        copied = self._clone(server, admin_a, agent)
        for manager_class in (AgentMemoryManager, InvocationTriggerManager):
            assert self._of(manager_class, admin_a, agent.id, model_registry)
            assert not self._of(
                manager_class, admin_a, copied["agent"]["id"], model_registry
            )
        assert {"memories", "triggers"} <= set(copied["left_out"]["never_copied"])

    def test_a_tool_that_no_longer_exists_is_counted(
        self, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        name = f"gone_{uuid.uuid4().hex[:8]}"
        self._grant(admin_a, agent, model_registry, name)
        self._grant(admin_a, agent, model_registry, "list_agents")
        self._m(AbilityManager, env("SYSTEM_ID"), model_registry).delete(
            ensure_ability(model_registry, name)
        )
        copied = self._clone(server, admin_a, agent)
        assert copied["left_out"]["tools_gone"] == 1
        assert copied["left_out"]["tools"] == []
        grants = self._m(AgentAbilityManager, admin_a, model_registry)
        assert [g.name for g in grants.grants(copied["agent"]["id"])] == ["list_agents"]

    def test_someone_elses_prompt_and_rotation_stay_behind(
        self, server, admin_a, team_a, teammate, model_registry
    ):
        """The teammate sees the agent, not what is its owner's alone: its
        text and its name are in neither the clone nor the file."""
        rotation = self._rotation(admin_a, model_registry)
        agent = self._agent(
            admin_a, model_registry, team_id=team_a.id, rotation_id=rotation.id
        )
        private = self._prompt(admin_a, agent, model_registry, "private words")
        self._prompt(admin_a, agent, model_registry, "shared", team_id=team_a.id)
        copied = self._clone(server, teammate, agent)
        made = copied["agent"]
        assert (made["user_id"], made["team_id"]) == (teammate.id, None)
        assert made["rotation_id"] is None
        assert copied["left_out"]["rotation"] is True
        assert copied["left_out"]["context_prompts"] == 1
        links = self._of(
            AgentContextPromptManager, teammate, made["id"], model_registry
        )
        assert len(links) == 1
        assert links[0].prompt_id != private.id
        file = self._export(server, teammate, agent)
        assert [p["content"] for p in file["context_prompts"]] == ["shared"]
        assert file["context_prompts_left_out"] == 1
        assert file["agent"]["rotation"] is None
        for answer in (json.dumps(copied), json.dumps(file)):
            for hidden in (
                private.id,
                private.name,
                "private words",
                rotation.id,
                rotation.name,
            ):
                assert hidden not in answer

    def test_an_agent_one_cannot_see_is_404(
        self, server, admin_a, admin_b, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        url = f"/v1/agent/{agent.id}"
        assert server.post(f"{url}/clone", headers=auth(admin_b)).status_code == 404
        assert server.get(f"{url}/export", headers=auth(admin_b)).status_code == 404
        assert server.post(f"{url}/clone").status_code == 401
        assert server.get(f"{url}/export").status_code == 401
        assert server.post(IMPORT, json=FILE).status_code == 401

    def test_a_clone_gets_only_tools_its_owner_may_grant(
        self, probes, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        self._grant(admin_a, agent, model_registry, USER_PROBE, PROBE_EXTENSION)
        self._grant(
            env("ROOT_ID"), agent, model_registry, SERVER_PROBE, PROBE_EXTENSION
        )
        copied = self._clone(server, admin_a, agent)
        assert copied["left_out"]["tools"] == [
            {"extension": PROBE_EXTENSION, "name": SERVER_PROBE}
        ]
        grants = self._m(AgentAbilityManager, admin_a, model_registry)
        assert [g.name for g in grants.grants(copied["agent"]["id"])] == [USER_PROBE]

    def test_pins_and_their_limits_come_along(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        pinned, off = (self._instance(admin_a, model_registry) for _ in range(2))
        self._link(admin_a, agent, pinned, model_registry)
        self._link(admin_a, agent, off, model_registry, enabled=False)
        ability_id = ensure_ability(model_registry, "thinking_turn")
        self._m(ProviderInstanceAgentAbilityManager, admin_a, model_registry).create(
            agent_id=agent.id,
            provider_instance_id=pinned.id,
            ability_id=ability_id,
            state=False,
        )
        made = self._clone(server, admin_a, agent)["agent"]["id"]
        pins = self._m(ProviderInstanceAgentManager, admin_a, model_registry)
        assert pins.pinned_and_off(made) == ([pinned.id], {off.id})
        limits = self._m(ProviderInstanceAgentAbilityManager, admin_a, model_registry)
        assert limits.allowed(made) == {pinned.id: set()}

    @pytest.mark.parametrize("enabled", [True, False])
    def test_a_clone_that_loses_a_restriction_has_no_rotation(
        self, enabled, server, admin_a, team_a, teammate, model_registry
    ):
        """Its rotation could otherwise send what it is told to a model the
        original was kept off."""
        rotation = self._rotation(admin_a, model_registry, team_id=team_a.id)
        agent = self._agent(
            admin_a, model_registry, team_id=team_a.id, rotation_id=rotation.id
        )
        copied = self._clone(server, teammate, agent)
        assert copied["agent"]["rotation_id"] == rotation.id
        own = self._instance(admin_a, model_registry)
        self._link(admin_a, agent, own, model_registry, enabled=enabled)
        copied = self._clone(server, teammate, agent)
        assert copied["agent"]["rotation_id"] is None
        assert copied["left_out"]["rotation"] is True
        assert copied["left_out"]["provider_instances"] == 1
        assert own.id not in json.dumps(copied)

    def test_a_failed_clone_leaves_nothing(
        self, server, admin_a, model_registry, monkeypatch
    ):
        agent = self._agent(admin_a, model_registry)
        self._grant(admin_a, agent, model_registry, "list_agents")

        def refuse(manager: Any, entity: Any) -> None:
            raise RuntimeError("the grant failed")

        monkeypatch.setattr(AgentAbilityManager, "create_validation", refuse)
        agents = self._m(AgentManager, admin_a, model_registry)
        with pytest.raises(RuntimeError):
            agents.clone_route(agent.id)
        assert agents.list(name=f"{agent.name} (copy)") == []

    def test_a_saved_agent_loads_as_a_new_one(self, server, admin_a, model_registry):
        rotation = self._rotation(admin_a, model_registry)
        agent = self._agent(
            admin_a,
            model_registry,
            rotation_id=rotation.id,
            image_url="https://example.com/a.png",
        )
        original = self._prompt(admin_a, agent, model_registry, "first")
        self._prompt(admin_a, agent, model_registry, "second")
        self._grant(admin_a, agent, model_registry, "list_agents")
        self._grant(admin_a, agent, model_registry, "list_tasks", enabled=False)
        file = self._export(server, admin_a, agent)
        assert file["agent"] == {
            "name": agent.name,
            "keeps_tags": False,
            "rotation": rotation.name,
        }
        assert file["tools"] == [{"extension": "ai_agents", "name": "list_agents"}]
        text = json.dumps(file)
        for own in (agent.id, admin_a.id, rotation.id, original.id, "example.com"):
            assert own not in text
        response = server.post(IMPORT, json=file, headers=auth(admin_a))
        assert response.status_code == 201, response.text
        loaded = response.json()["agent"]
        assert (loaded["name"], loaded["rotation_id"]) == (agent.name, None)
        contents = self._m(AgentContextPromptManager, admin_a, model_registry).contents
        assert contents(loaded["id"]) == ["first", "second"]
        links = self._of(
            AgentContextPromptManager, admin_a, loaded["id"], model_registry
        )
        assert original.id not in {link.prompt_id for link in links}

    def test_an_agent_from_a_file_says_so_for_good(
        self, server, admin_a, model_registry
    ):
        """What a client warns by before tools are granted: read back later,
        kept by a copy, and nobody's to clear or to claim."""
        response = server.post(IMPORT, json=FILE, headers=auth(admin_a))
        assert response.status_code == 201, response.text
        loaded = response.json()["agent"]
        assert loaded["imported"] is True
        agents = self._m(AgentManager, admin_a, model_registry)
        agents.update(id=loaded["id"], name="Mine now", imported=False)
        kept = agents.get(id=loaded["id"])
        assert (kept.name, kept.imported) == ("Mine now", True)
        assert self._clone(server, admin_a, kept)["agent"]["imported"] is True
        own = agents.create(name="Written here", imported=True)
        assert own.imported is False
        assert self._clone(server, admin_a, own)["agent"]["imported"] is False

    def test_a_file_grants_nothing(self, server, admin_b, model_registry):
        """Its tools are only listed, as the text they are."""
        tools = [*FILE["tools"], {"extension": "<b>x</b>", "name": "'; drop"}]
        ensure_ability(model_registry, "list_agents")
        response = server.post(
            IMPORT, json={**FILE, "tools": tools}, headers=auth(admin_b)
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["agent"]["user_id"] == admin_b.id
        assert body["agent"]["keeps_tags"] is True
        assert body["left_out"]["tools"] == tools
        assert body["left_out"]["rotation"] is True
        assert body["left_out"]["context_prompts"] == 1
        made = body["agent"]["id"]
        assert self._of(AgentAbilityManager, admin_b, made, model_registry) == []
        prompts = self._m(PromptManager, admin_b, model_registry)
        links = self._of(AgentContextPromptManager, admin_b, made, model_registry)
        assert {prompts.get(id=link.prompt_id).user_id for link in links} == {
            admin_b.id
        }

    @pytest.mark.parametrize(
        "change",
        [
            {"format": "zephyrex.conversation"},
            {"version": 2},
            {"user_id": "someone"},
            {"agent": {"name": "Helper", "team_id": "a-team"}},
            {"agent": {"name": ""}},
            {"tools": [{"extension": "ai", "name": "x", "ability_id": "1"}]},
            {"tools": [{"extension": "ai", "name": "x"}] * 1001},
            {"context_prompts": [{"name": "p", "content": "c", "id": "1"}]},
            {"context_prompts": [{"name": "p", "content": "c"}] * 101},
            {
                "context_prompts": [
                    {"name": "p", "content": "c" * (MAX_PROMPT_CHARACTERS + 1)}
                ]
            },
            {
                "context_prompts": [
                    {"name": "p", "content": "c" * MAX_PROMPT_CHARACTERS}
                ]
                * 5
                + [{"name": "p", "content": "", "description": "d"}]
            },
        ],
    )
    def test_a_file_that_is_no_agents_or_too_large_is_422(
        self, change, server, admin_a, model_registry
    ):
        agents = self._m(AgentManager, admin_a, model_registry)
        name = f"Refused {uuid.uuid4()}"
        file = {**FILE, "agent": {**FILE["agent"], "name": name}, **change}
        response = server.post(IMPORT, json=file, headers=auth(admin_a))
        assert response.status_code == 422, response.text
        assert agents.list(name=name) == []

    def test_an_agent_too_large_for_a_file_is_409(
        self, server, admin_a, model_registry, monkeypatch
    ):
        from zephyrex.extensions.ai_agents import AgentFile as file_module

        agent = self._agent(admin_a, model_registry)
        self._prompt(admin_a, agent, model_registry, "one")
        self._prompt(admin_a, agent, model_registry, "two")
        monkeypatch.setattr(file_module, "MAX_FILE_PROMPTS", 1)
        response = server.get(f"/v1/agent/{agent.id}/export", headers=auth(admin_a))
        assert response.status_code == 409, response.text

# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a turn reads before it starts costs the same however long the
agent's history is.

Characterization first: the prompt's turn-history placeholders keep their
values. Then the cost: the turn's prompt used to read every turn the agent
ever took, three times, and sort them in Python; its grants were two catalog
reads per grant. Both are now bounded queries."""

import re
import uuid

from sqlalchemy import event
from sqlalchemy.engine import Engine

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
    RECENT_TURNS,
    AgentTurnExecutor,
    ensure_ability,
)
from zephyrex.extensions.ai_agents.AgentTurnExecutor_test import ScriptedChat, _text
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AbilityGrant,
    AgentAbilityManager,
    AgentContextPromptManager,
    AgentManager,
    InvocationInstanceManager,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.ai_agents.UntrustedText import UNTRUSTED_NOTICE, untrusted
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import PromptManager
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Extensions import AbilityManager, ExtensionManager

THOUGHT_IS_DATA = "[previous thought: in the turn's message, as untrusted data]"
HISTORY_TEMPLATE = (
    "N={{ITERATIONS}}|PT={{PREVIOUS_THOUGHT}}|RA={RECENT_ACTIVITY}"
    "|PTS={{PREVIOUS_THOUGHTS}}|IC={INVOCATION_CONTEXT}"
)


class TestTurnPromptCost(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    def _agent(self, user, model_registry, template=HISTORY_TEMPLATE):
        agent = AgentManager(
            requester_id=user.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")
        prompt = PromptManager(
            requester_id=user.id, model_registry=model_registry
        ).create(name="history", description="", content=template)
        AgentContextPromptManager(
            requester_id=user.id, model_registry=model_registry
        ).create(agent_id=agent.id, prompt_id=prompt.id)
        return agent

    def _instances(self, user, model_registry):
        return InvocationInstanceManager(
            requester_id=user.id, model_registry=model_registry
        )

    async def _take_turn(self, agent, user, model_registry, thought):
        instance = self._instances(user, model_registry).create(
            agent_id=agent.id, payload="go"
        )
        await AgentTurnExecutor(
            model_registry=model_registry,
            requester_id=user.id,
            chat_fn=ScriptedChat([_text(thought)]),
        ).run(instance.id)

    def _prompt(self, agent, instance, user, model_registry):
        """The system prompt less its untrusted-data notice, and the turn's
        user message, where the previous thought is fenced."""
        system, context = AgentTurnExecutor(
            model_registry=model_registry, requester_id=user.id
        )._turn_prompts(agent, instance, user.id)
        return system.removesuffix(f"\n\n{UNTRUSTED_NOTICE}"), context

    async def test_history_placeholders_keep_their_values(
        self, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        for number in range(7):
            await self._take_turn(agent, admin_a, model_registry, f"thought {number}")
        current = self._instances(admin_a, model_registry).create(
            agent_id=agent.id, payload="now"
        )
        prompt, context = self._prompt(agent, current, admin_a, model_registry)
        recent = "; ".join(["pending turn"] + ["succeeded turn"] * (RECENT_TURNS - 1))
        assert prompt == (
            f"N=8|PT={THOUGHT_IS_DATA}|RA={recent}|PTS={recent}"
            "|IC=an ad-hoc invocation"
        )
        assert untrusted("previous thought", "thought 6") in context

    async def test_a_first_turn_has_no_history(self, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        current = self._instances(admin_a, model_registry).create(
            agent_id=agent.id, payload="now"
        )
        prompt, context = self._prompt(agent, current, admin_a, model_registry)
        assert prompt == (
            f"N=1|PT={THOUGHT_IS_DATA}|RA=pending turn|PTS=pending turn"
            "|IC=an ad-hoc invocation"
        )
        assert "previous thought" not in context

    async def test_a_later_turn_is_not_the_previous_one(self, admin_a, model_registry):
        """The previous thought is the turn's own predecessor's, even when
        the prompt of an earlier turn is built after later ones exist."""
        agent = self._agent(admin_a, model_registry)
        await self._take_turn(agent, admin_a, model_registry, "first")
        earlier = self._instances(admin_a, model_registry).create(
            agent_id=agent.id, payload="earlier"
        )
        await self._take_turn(agent, admin_a, model_registry, "later")
        _, context = self._prompt(agent, earlier, admin_a, model_registry)
        assert untrusted("previous thought", "first") in context

    def test_the_prompt_reads_a_bounded_number_of_turns(
        self, admin_a, model_registry, monkeypatch
    ):
        agent = self._agent(admin_a, model_registry)
        instances = self._instances(admin_a, model_registry)
        for _ in range(RECENT_TURNS * 3):
            instances.create(agent_id=agent.id, payload="old")
        current = instances.create(agent_id=agent.id, payload="now")

        read = []
        real_list = InvocationInstanceManager.list

        def counted(self, *args, **kwargs):
            rows = real_list(self, *args, **kwargs)
            read.append(len(rows))
            return rows

        monkeypatch.setattr(InvocationInstanceManager, "list", counted)
        prompt, _ = self._prompt(agent, current, admin_a, model_registry)
        assert f"N={RECENT_TURNS * 3 + 1}|" in prompt
        assert read and max(read) <= RECENT_TURNS

    def test_grants_read_the_catalog_once_however_many(self, admin_a, model_registry):
        tables = {
            "ability": AbilityManager(
                requester_id=env("SYSTEM_ID"), model_registry=model_registry
            ).DB.__tablename__,
            "extension": ExtensionManager(
                requester_id=env("SYSTEM_ID"), model_registry=model_registry
            ).DB.__tablename__,
        }
        patterns = {
            key: re.compile(rf'\bfrom\s+"?{re.escape(name)}"?\b')
            for key, name in tables.items()
        }

        def reads(count):
            agent = AgentManager(
                requester_id=admin_a.id, model_registry=model_registry
            ).create(name=f"Agent {uuid.uuid4()}")
            grants = AgentAbilityManager(
                requester_id=admin_a.id, model_registry=model_registry
            )
            names = [f"grant_probe_{uuid.uuid4().hex[:8]}" for _ in range(count)]
            for name in names:
                grants.create(
                    agent_id=agent.id, ability_id=ensure_ability(model_registry, name)
                )
            seen = {"ability": 0, "extension": 0}

            def before(conn, cursor, statement, parameters, context, many):
                lowered = statement.lower().strip()
                if lowered.startswith("select"):
                    for key, pattern in patterns.items():
                        if pattern.search(lowered):
                            seen[key] += 1

            event.listen(Engine, "before_cursor_execute", before)
            try:
                found = grants.grants(agent.id)
            finally:
                event.remove(Engine, "before_cursor_execute", before)
            assert sorted(g.name for g in found) == sorted(names)
            assert all(isinstance(g, AbilityGrant) for g in found)
            assert {g.extension for g in found} == {"ai_agents"}
            return seen

        assert reads(1) == reads(6)

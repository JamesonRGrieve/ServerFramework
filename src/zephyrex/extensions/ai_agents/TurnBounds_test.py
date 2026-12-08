# SPDX-License-Identifier: AGPL-3.0-or-later
"""What one agent turn may spend: tool calls, result text, working memory.

Holes these close:

- ``max_steps`` bounded the model's round trips, not the tool calls in one
  reply: a reply listing a thousand calls ran a thousand abilities (each
  perhaps paid). A turn now runs at most MAX_TOOL_CALLS_PER_TURN, and
  refuses the rest without running them;
- a tool's result went whole into the model's messages (re-sent on every
  later step) and into its activity's body: a hostile page or MCP server
  answering megabytes stored and re-sent megabytes. A result is now cut at
  MAX_TOOL_RESULT_CHARACTERS, saying how much was cut;
- short-term memory had no bound on a key, its content or how many keys
  an agent keeps, and every entry goes into every turn's prompt. A key is
  now at most MAX_MEMORY_KEY_CHARACTERS, content at most
  MAX_MEMORY_CHARACTERS, and an agent keeps at most
  MAX_SHORT_TERM_MEMORIES entries."""

import json
import uuid

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents import AgentTurnExecutor as executor_module
from zephyrex.extensions.ai_agents.AbilityInvoker import AbilityInvoker
from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
    MAX_TOOL_CALLS_PER_TURN,
    MAX_TOOL_RESULT_CHARACTERS,
    MEMORIZE_ABILITY,
    AgentTurnExecutor,
    ensure_ability,
)
from zephyrex.extensions.ai_agents.AgentTurnExecutor_test import (
    ScriptedChat,
    _text,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    MAX_MEMORY_KEY_CHARACTERS,
    MAX_SHORT_TERM_MEMORIES,
    ActivityManager,
    AgentAbilityManager,
    AgentManager,
    AgentMemoryManager,
    InvocationInstanceManager,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.ai_memories.BLL_AI_Memories import MAX_MEMORY_CHARACTERS


def _calls(name, count, arguments="{}"):
    return {
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": f"call_{n}", "name": name, "arguments": arguments}
                for n in range(count)
            ],
        }
    }


class TestTurnBounds(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    def _agent(self, user, model_registry, *granted):
        agent = AgentManager(
            requester_id=user.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")
        for name in granted:
            AgentAbilityManager(
                requester_id=user.id, model_registry=model_registry
            ).create(agent_id=agent.id, ability_id=ensure_ability(model_registry, name))
        return agent

    async def _run(self, agent, user, model_registry, script):
        instance = InvocationInstanceManager(
            requester_id=user.id, model_registry=model_registry
        ).create(agent_id=agent.id, payload="go")
        chat = ScriptedChat(script)
        summary = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=user.id, chat_fn=chat
        ).run(instance.id)
        return instance, summary, chat

    async def test_a_turn_runs_a_bounded_number_of_tool_calls(
        self, admin_a, model_registry, monkeypatch
    ):
        ran = []

        async def invoke(self, tool, arguments, allowed):
            ran.append(tool)
            return "ok"

        monkeypatch.setattr(AbilityInvoker, "invoke", invoke)
        agent = self._agent(admin_a, model_registry, "list_agents")
        extra = 10
        _, summary, chat = await self._run(
            agent,
            admin_a,
            model_registry,
            [_calls("list_agents", MAX_TOOL_CALLS_PER_TURN + extra), _text("done")],
        )
        assert summary["status"] == "succeeded"
        assert len(ran) == MAX_TOOL_CALLS_PER_TURN
        told = [m for m in chat.calls[1]["messages"] if m.get("role") == "tool"]
        assert len(told) == MAX_TOOL_CALLS_PER_TURN + extra
        assert all("tool calls" in m["content"] for m in told[-extra:])

    async def test_a_tool_result_is_cut_to_the_bound(
        self, admin_a, model_registry, monkeypatch
    ):
        huge = "x" * (MAX_TOOL_RESULT_CHARACTERS * 3)

        async def invoke(self, tool, arguments, allowed):
            return huge

        monkeypatch.setattr(AbilityInvoker, "invoke", invoke)
        agent = self._agent(admin_a, model_registry, "list_agents")
        instance, _, chat = await self._run(
            agent,
            admin_a,
            model_registry,
            [_calls("list_agents", 1), _text("done")],
        )
        told = chat.calls[1]["messages"][-1]["content"]
        assert len(told) < MAX_TOOL_RESULT_CHARACTERS + 200
        assert f"{MAX_TOOL_RESULT_CHARACTERS * 2} more characters" in told
        bodies = [
            a.body
            for a in ActivityManager(
                requester_id=admin_a.id, model_registry=model_registry
            ).list(invocation_instance_id=instance.id)
            if a.parent_id is not None
        ]
        assert bodies and all(len(b) < MAX_TOOL_RESULT_CHARACTERS + 200 for b in bodies)

    def test_short_term_memory_is_bounded(self, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        memory = AgentMemoryManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        for refused in (
            ("k" * (MAX_MEMORY_KEY_CHARACTERS + 1), "fine"),
            ("fine", "c" * (MAX_MEMORY_CHARACTERS + 1)),
        ):
            with pytest.raises(HTTPException) as error:
                memory.remember(agent.id, *refused)
            assert error.value.status_code == 422
        for n in range(MAX_SHORT_TERM_MEMORIES):
            memory.remember(agent.id, f"key{n}", "v")
        memory.remember(agent.id, "key0", "rewritten")  # a kept key: fine
        with pytest.raises(HTTPException) as full:
            memory.remember(agent.id, "one-too-many", "v")
        assert full.value.status_code == 422
        assert len(memory.as_dict(agent.id)) == MAX_SHORT_TERM_MEMORIES

    async def test_memorize_past_a_bound_is_told_not_failed(
        self, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry, MEMORIZE_ABILITY)
        big = json.dumps({"key": "k", "body": "c" * (MAX_MEMORY_CHARACTERS + 1)})
        _, summary, chat = await self._run(
            agent,
            admin_a,
            model_registry,
            [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {"id": "c1", "name": MEMORIZE_ABILITY, "arguments": big}
                        ],
                    }
                },
                _text("done"),
            ],
        )
        assert summary["status"] == "succeeded"
        assert "Nothing memorized" in chat.calls[1]["messages"][-1]["content"]
        assert "k" not in AgentMemoryManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).as_dict(agent.id)


def test_the_bounds_are_set():
    assert 0 < executor_module.MAX_TOOL_CALLS_PER_TURN <= 64
    assert 0 < executor_module.MAX_TOOL_RESULT_CHARACTERS <= 100_000

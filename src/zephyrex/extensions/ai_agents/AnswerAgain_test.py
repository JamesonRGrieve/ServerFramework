# SPDX-License-Identifier: AGPL-3.0-or-later
"""Having a message answered again: a new branch, the same agents, the answer
there was kept, and each answer in the branch it was asked for in."""

import json
import uuid
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents import BLL_AI_Agents
from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
    SPEAK_ABILITY,
    AgentTurnExecutor,
    ensure_ability,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentAbilityManager,
    AgentManager,
    ConversationAgentManager,
    InvocationInstanceManager,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

AGAIN = "/v1/conversation_agent/answer-again"


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestAnswerAgain(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    @pytest.fixture
    def woken(self, monkeypatch: Any) -> List[Any]:
        """The messages agents were woken for and the branch each answer
        goes in, instead of turns on a model."""
        calls: List[Any] = []

        async def wake(registry: Any, message: Any, branch_id: Any = None) -> None:
            calls.append((message.id, branch_id))

        monkeypatch.setattr(BLL_AI_Agents, "_wake_agents_for", wake)
        return calls

    def _conversations(self, user: Any, model_registry: Any) -> ConversationManager:
        return ConversationManager(requester_id=user.id, model_registry=model_registry)

    @pytest.fixture
    def agent(self, admin_a: Any, model_registry: Any) -> Any:
        made = AgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")
        AgentAbilityManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(
            agent_id=made.id, ability_id=ensure_ability(model_registry, SPEAK_ABILITY)
        )
        return made

    @pytest.fixture
    def asked(self, admin_a: Any, agent: Any, woken: Any, model_registry: Any) -> Any:
        """admin_a's question, answered once, where the agent answers."""
        conversations = self._conversations(admin_a, model_registry)
        chat = conversations.create(name=f"Chat {uuid.uuid4()}")
        ConversationAgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(
            agent_id=agent.id, conversation_id=chat.id, active=True, auto_respond=True
        )
        question = conversations.messages.create(
            conversation_id=chat.id, content="Tea?"
        )
        conversations.messages.create_agent_message(
            conversation_id=chat.id, content="No."
        )
        return question

    def _again(self, server: Any, user: Any, message_id: str) -> Any:
        return server.post(AGAIN, json={"message_id": message_id}, headers=auth(user))

    def _says(self, user: Any, model_registry: Any, chat_id: str, *branch: Any) -> Any:
        messages = self._conversations(user, model_registry).messages
        return [m.content for m in messages.recent(chat_id, 50, *branch)]

    async def _answer(
        self, agent: Any, owner: Any, model_registry: Any, question: Any, **turn: Any
    ) -> None:
        """The agent's turn on the question, in which it says "Yes."."""
        made = InvocationInstanceManager(
            requester_id=owner.id, model_registry=model_registry
        ).create_trusted(
            agent_id=agent.id, trigger_message_id=question.id, payload="Tea?", **turn
        )
        script = [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "name": SPEAK_ABILITY,
                        "arguments": json.dumps({"message": "Yes."}),
                    }
                ],
            },
            {"role": "assistant", "content": "Done."},
        ]

        async def chat(messages: Any, tools: Any) -> Dict[str, Any]:
            return {"message": script.pop(0)}

        summary = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=owner.id, chat_fn=chat
        ).run(made.id)
        assert (summary["status"], summary["spoke"]) == ("succeeded", True), summary

    def test_an_agents_ability_asks_for_no_answer(
        self, admin_a, asked, woken, model_registry
    ):
        """Else agents could have each other answer without end."""
        before = len(woken)
        manager = ConversationAgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        marked = BLL_AI_Agents.IN_AGENT_ABILITY.set(True)
        try:
            with pytest.raises(HTTPException) as refused:
                manager.answer_again(asked.id)
        finally:
            BLL_AI_Agents.IN_AGENT_ABILITY.reset(marked)
        assert refused.value.status_code == 409
        assert len(woken) == before

    async def test_the_new_answer_is_beside_the_old(
        self, server, admin_a, agent, asked, woken, model_registry
    ):
        chat = asked.conversation_id
        messages = self._conversations(admin_a, model_registry).messages
        answer = messages.recent(chat, 1)[0]
        woken.clear()
        response = self._again(server, admin_a, answer.id)
        assert response.status_code == 202, response.text
        branch = response.json()["branch_id"]
        assert response.json()["message_id"] == asked.id
        self._settled(woken)
        assert woken == [(asked.id, branch)]
        # The reader looks at another branch meanwhile; the answer still
        # goes where it was asked for.
        self._conversations(admin_a, model_registry).switch_branch(chat, None)
        await self._answer(
            agent, admin_a, model_registry, asked, reply_branch_id=branch
        )
        assert self._says(admin_a, model_registry, chat) == ["Tea?", "No."]
        assert self._says(admin_a, model_registry, chat, branch) == ["Tea?", "Yes."]

    async def test_an_answer_follows_its_message_not_the_reader(
        self, admin_a, agent, asked, model_registry
    ):
        chat = asked.conversation_id
        conversations = self._conversations(admin_a, model_registry)
        rewritten = conversations.messages.rewrite(asked.id, "Coffee?")
        conversations.switch_branch(chat, None)
        await self._answer(agent, admin_a, model_registry, rewritten)
        assert self._says(admin_a, model_registry, chat) == ["Tea?", "No."]
        shown = self._says(admin_a, model_registry, chat, rewritten.branch_id)
        assert shown == ["Coffee?", "Yes."]

    def _settled(self, woken: List[Any]) -> None:
        """Wait for the agents to have been woken, in the background."""
        import time

        deadline = time.time() + 10
        while not woken and time.time() < deadline:
            time.sleep(0.05)

    def test_a_stranger_is_told_nothing(self, server, admin_b, asked, woken):
        woken.clear()
        assert self._again(server, admin_b, asked.id).status_code == 404
        assert woken == []

    def test_nobody_to_answer(self, server, admin_a, woken, model_registry):
        conversations = self._conversations(admin_a, model_registry)
        chat = conversations.create(name=f"Chat {uuid.uuid4()}")
        alone = conversations.messages.create(conversation_id=chat.id, content="Hm")
        assert self._again(server, admin_a, alone.id).status_code == 409
        unasked = conversations.create(name=f"Chat {uuid.uuid4()}")
        said = conversations.messages.create_agent_message(
            conversation_id=unasked.id, content="Good morning"
        )
        assert self._again(server, admin_a, said.id).status_code == 409
        # Neither was put on a new branch.
        for each in (chat, unasked):
            assert conversations.get(id=each.id).branch_id is None

    def test_a_client_cannot_name_the_branch_of_a_turn(
        self, server, admin_a, agent, asked
    ):
        turn = {
            "agent_id": agent.id,
            "trigger_message_id": asked.id,
            "reply_branch_id": str(uuid.uuid4()),
        }
        response = server.post(
            "/v1/invocation-instance",
            json={"invocation_instance": turn},
            headers=auth(admin_a),
        )
        if response.status_code == 201:
            made = response.json()["invocation_instance"]
            assert made["reply_branch_id"] is None
        else:
            assert response.status_code == 422, response.text

    def test_query_probes_flat_with_unrelated_data(
        self, server, admin_a, asked, model_registry
    ):
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        context = ProbeContext(
            server=server,
            user=admin_a,
            team=None,
            entity=None,
            headers=auth(admin_a),
        )
        context.extra["message_id"] = asked.id
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            model_registry.database_manager.engine,
            extension_tables(
                model_registry.database_manager.Base.metadata, "ai_agents"
            ),
        )


def _probe_again(context: ProbeContext) -> Any:
    return context.server.post(
        AGAIN,
        json={"message_id": context.extra["message_id"]},
        headers=context.headers,
    )


QUERY_PROBES = {"ConversationAgentManager.answer_again_route": _probe_again}

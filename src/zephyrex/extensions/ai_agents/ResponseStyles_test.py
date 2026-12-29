# SPDX-License-Identifier: AGPL-3.0-or-later
"""How an agent's answers sound, chosen per conversation: what its model is
told on a real turn, and who may choose it."""

import uuid
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    RESPONSE_STYLES,
    AgentManager,
    ConversationAgentManager,
    InvocationInstanceManager,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import PromptManager
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager

OWN_STYLE = "Rhyme, and keep {CURRENT_TIME} as it is."


class TestResponseStyles(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    @pytest.fixture
    def agent(self, admin_a: Any, model_registry: Any) -> Any:
        return AgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")

    def _prompt(self, owner: Any, model_registry: Any) -> Any:
        return PromptManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Rhymes {uuid.uuid4()}", content=OWN_STYLE)

    def _seat(self, agent: Any, owner: Any, model_registry: Any, **style: Any) -> Any:
        chat = ConversationManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Chat {uuid.uuid4()}")
        return self._seats(owner, model_registry).create(
            agent_id=agent.id, conversation_id=chat.id, **style
        )

    def _seats(self, user: Any, model_registry: Any) -> ConversationAgentManager:
        return ConversationAgentManager(
            requester_id=user.id, model_registry=model_registry
        )

    async def _told(
        self, agent: Any, conversation_id: str, owner: Any, model_registry: Any
    ) -> str:
        """The system prompt of the agent's turn on a message there."""
        # An agent's message, so posting it wakes nobody.
        message = ConversationManager(
            requester_id=owner.id, model_registry=model_registry
        ).messages.create_agent_message(
            conversation_id=conversation_id, content="Tell me about tea."
        )
        turn = InvocationInstanceManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(agent_id=agent.id, trigger_message_id=message.id, payload="Tea?")
        prompts: List[str] = []

        async def chat(messages: Any, tools: Any) -> Dict[str, Any]:
            prompts.append(messages[0]["content"])
            return {"message": {"role": "assistant", "content": "Done."}}

        summary = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=owner.id, chat_fn=chat
        ).run(turn.id)
        assert summary["status"] == "succeeded", summary
        return prompts[0]

    async def test_each_conversation_has_its_own_style(
        self, admin_a, agent, model_registry
    ):
        short = self._seat(agent, admin_a, model_registry, response_style="short")
        plain = self._seat(agent, admin_a, model_registry)
        told = await self._told(agent, short.conversation_id, admin_a, model_registry)
        assert RESPONSE_STYLES["short"] in told
        told = await self._told(agent, plain.conversation_id, admin_a, model_registry)
        assert not any(style in told for style in RESPONSE_STYLES.values())
        assert "How your answers sound" not in told

    async def test_a_style_of_ones_own_is_added_as_written(
        self, admin_a, agent, model_registry
    ):
        prompt = self._prompt(admin_a, model_registry)
        seat = self._seat(
            agent,
            admin_a,
            model_registry,
            response_style="formal",
            prompt_id=prompt.id,
        )
        told = await self._told(agent, seat.conversation_id, admin_a, model_registry)
        assert RESPONSE_STYLES["formal"] in told
        assert OWN_STYLE in told
        PromptManager(requester_id=admin_a.id, model_registry=model_registry).delete(
            prompt.id
        )
        told = await self._told(agent, seat.conversation_id, admin_a, model_registry)
        assert RESPONSE_STYLES["formal"] in told
        assert OWN_STYLE not in told

    async def test_a_style_is_changed_and_taken_off(
        self, admin_a, agent, model_registry
    ):
        seat = self._seat(agent, admin_a, model_registry, response_style="short")
        seats = self._seats(admin_a, model_registry)
        seats.update(seat.id, response_style="detailed")
        told = await self._told(agent, seat.conversation_id, admin_a, model_registry)
        assert RESPONSE_STYLES["detailed"] in told
        assert RESPONSE_STYLES["short"] not in told
        seats.update(seat.id, response_style=None)
        told = await self._told(agent, seat.conversation_id, admin_a, model_registry)
        assert "How your answers sound" not in told

    def test_an_unknown_style_is_refused(self, server, admin_a, agent, model_registry):
        seat = self._seat(agent, admin_a, model_registry)
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        response = server.put(
            f"/v1/conversation_agent/{seat.id}",
            json={"conversation_agent": {"response_style": "shouting"}},
            headers=headers,
        )
        assert response.status_code == 422, response.text

    def test_a_prompt_one_cannot_see_is_no_style(
        self, admin_a, admin_b, agent, model_registry
    ):
        theirs = self._prompt(admin_b, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._seat(agent, admin_a, model_registry, prompt_id=theirs.id)
        assert refused.value.status_code == 404
        seat = self._seat(agent, admin_a, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._seats(admin_a, model_registry).update(seat.id, prompt_id=theirs.id)
        assert refused.value.status_code == 404

    def test_only_who_edits_the_agent_sets_its_style(
        self, admin_a, admin_b, agent, model_registry
    ):
        """The style goes in the agent's system prompt."""
        seat = self._seat(agent, admin_a, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._seats(admin_b, model_registry).update(seat.id, response_style="short")
        assert refused.value.status_code in (403, 404)
        kept = self._seats(admin_a, model_registry).get(id=seat.id)
        assert kept.response_style is None

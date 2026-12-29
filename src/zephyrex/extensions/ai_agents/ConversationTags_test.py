# SPDX-License-Identifier: AGPL-3.0-or-later
"""An agent that keeps a conversation's tags: off by default, only tags there
are, only its own taken off, and never a turn lost over it."""

import json
import uuid
from typing import Any, Dict, List, Optional, Set

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentManager,
    InvocationInstanceManager,
)
from zephyrex.extensions.ai_agents.BLL_AI_ExtensionRules import TeamExtensionManager
from zephyrex.extensions.ai_agents.ConversationTags import INSTRUCTIONS, chosen_tags
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.extensions.meta_labels.BLL_Meta_Labels import (
    LabelLinkManager,
    LabelManager,
)
from zephyrex.logic.BLL_Extensions import ExtensionManager


@pytest.mark.parametrize(
    "answer, chosen",
    [
        ('["billing"]', {"1"}),
        ('```json\n["billing", "travel"]\n```', {"1", "2"}),
        ('["billing", "made-up", 3]', {"1"}),
        ("[]", set()),
        ("None of them fits.", None),
        ("[billing]", None),
        (None, None),
    ],
)
def test_only_tags_there_are_can_be_chosen(
    answer: Optional[str], chosen: Optional[Set[str]]
) -> None:
    assert chosen_tags(answer, {"billing": "1", "travel": "2"}) == chosen


class TestConversationTags(ExtensionServerMixin):
    extension_class = EXT_AI_Agents
    with_optional_extensions = ("meta_labels",)

    @pytest.fixture
    def tags(self, admin_a: Any, model_registry: Any) -> Dict[str, str]:
        """Three tags of admin_a's: their names by what they are for."""
        labels = LabelManager(requester_id=admin_a.id, model_registry=model_registry)
        suffix = uuid.uuid4().hex[:8]
        named = {kind: f"{kind}-{suffix}" for kind in ("billing", "travel", "urgent")}
        for name in named.values():
            labels.create(name=name)
        return named

    @pytest.fixture
    def question(self, admin_a: Any, model_registry: Any) -> Any:
        conversations = ConversationManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        chat = conversations.create(name=f"Chat {uuid.uuid4()}")
        return conversations.messages.create(
            conversation_id=chat.id, content="Where is my invoice?"
        )

    def _agent(self, owner: Any, model_registry: Any, **fields: Any) -> Any:
        return AgentManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}", **fields)

    async def _turn(
        self, agent: Any, owner: Any, model_registry: Any, question: Any, answer: Any
    ) -> List[Any]:
        """The agent's turn on the question; what it was asked about tags."""
        turn = InvocationInstanceManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(agent_id=agent.id, trigger_message_id=question.id, payload="Hm?")
        asked: List[Any] = []

        async def chat(messages: Any, tools: Any) -> Dict[str, Any]:
            content = "Done."
            if messages[0]["content"] == INSTRUCTIONS:
                asked.append(messages[1]["content"])
                if isinstance(answer, Exception):
                    raise answer
                content = answer
            return {"message": {"role": "assistant", "content": content}}

        summary = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=owner.id, chat_fn=chat
        ).run(turn.id)
        assert summary["status"] == "succeeded", summary
        return asked

    def _on(self, owner: Any, model_registry: Any, question: Any) -> Dict[str, Any]:
        """The tags on the conversation: which agent put each there."""
        labels = LabelManager(requester_id=owner.id, model_registry=model_registry)
        links = LabelLinkManager(requester_id=owner.id, model_registry=model_registry)
        return {
            labels.get(id=link.label_id).name: link.agent_id
            for link in links.list(
                target_type="conversation", target_id=question.conversation_id
            )
        }

    async def test_an_agent_not_asked_to_keeps_none(
        self, admin_a, model_registry, tags, question
    ):
        agent = self._agent(admin_a, model_registry)
        asked = await self._turn(agent, admin_a, model_registry, question, "[]")
        assert asked == []

    async def test_none_are_kept_where_the_tags_are_switched_off(
        self, server, admin_a, team_a, model_registry, tags, question
    ):
        agent = self._agent(admin_a, model_registry, keeps_tags=True, team_id=team_a.id)
        [labels] = ExtensionManager.as_system(model_registry).list(name="meta_labels")
        rule = TeamExtensionManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(team_id=team_a.id, extension_id=labels.id, rule="off")
        names = json.dumps([tags["billing"]])
        try:
            asked = await self._turn(agent, admin_a, model_registry, question, names)
        finally:
            TeamExtensionManager(
                requester_id=admin_a.id, model_registry=model_registry
            ).delete(id=rule.id)
        assert asked == []
        assert self._on(admin_a, model_registry, question) == {}

    async def test_it_changes_only_its_own_tags(
        self, admin_a, model_registry, tags, question
    ):
        agent = self._agent(admin_a, model_registry, keeps_tags=True)
        labels = LabelManager(requester_id=admin_a.id, model_registry=model_registry)
        [urgent] = labels.list(name=tags["urgent"])
        LabelLinkManager(requester_id=admin_a.id, model_registry=model_registry).create(
            label_id=urgent.id,
            target_type="conversation",
            target_id=question.conversation_id,
        )

        async def answers(*kinds: str) -> Dict[str, Any]:
            names = json.dumps([tags[kind] for kind in kinds])
            [asked] = await self._turn(agent, admin_a, model_registry, question, names)
            assert "Where is my invoice?" in asked and tags["travel"] in asked
            return self._on(admin_a, model_registry, question)

        assert await answers("billing", "urgent") == {
            tags["urgent"]: None,
            tags["billing"]: agent.id,
        }
        # Its own goes; the person's stays, though it no longer names it.
        assert await answers("travel") == {
            tags["urgent"]: None,
            tags["travel"]: agent.id,
        }

    @pytest.mark.parametrize("answer", ["I'd say billing.", RuntimeError("gone")])
    async def test_no_answer_changes_nothing(
        self, admin_a, model_registry, tags, question, answer
    ):
        agent = self._agent(admin_a, model_registry, keeps_tags=True)
        named = json.dumps([tags["billing"]])
        await self._turn(agent, admin_a, model_registry, question, named)
        await self._turn(agent, admin_a, model_registry, question, answer)
        assert self._on(admin_a, model_registry, question) == {
            tags["billing"]: agent.id
        }

    def test_a_client_cannot_put_a_tag_as_an_agent(
        self, server, admin_a, model_registry, tags, question
    ):
        labels = LabelManager(requester_id=admin_a.id, model_registry=model_registry)
        [billing] = labels.list(name=tags["billing"])
        body = {
            "label_id": billing.id,
            "target_type": "conversation",
            "target_id": question.conversation_id,
            "agent_id": str(uuid.uuid4()),
        }
        server.post(
            "/v1/label-links",
            json={"label_link": body},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert not any(self._on(admin_a, model_registry, question).values())

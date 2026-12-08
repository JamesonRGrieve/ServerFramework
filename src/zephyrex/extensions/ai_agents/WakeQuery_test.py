# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which seated agents a conversation message wakes: one trigger query,
however many seats.

``_woken_seats`` runs on every message posted in a conversation with
agents in it, and read each seat's triggers with a query of its own. It
now reads them all at once."""

import uuid

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentManager,
    ConversationAgentManager,
    InvocationTriggerManager,
    _woken_seats,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents

SEATS = 6


class TestWakeQuery(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    def test_one_trigger_query_wakes_the_right_seats(
        self, admin_a, model_registry, monkeypatch
    ):
        from types import SimpleNamespace

        from zephyrex.extensions.conversations.BLL_Conversations import (
            ConversationManager,
        )

        conversation = ConversationManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(name=f"Chat {uuid.uuid4()}")
        agents = AgentManager(requester_id=admin_a.id, model_registry=model_registry)
        seats = ConversationAgentManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        triggers = InvocationTriggerManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        listening, auto, silent = set(), set(), set()
        for n in range(SEATS):
            agent = agents.create(name=f"Agent {uuid.uuid4()}")
            kind = n % 3
            seats.create(
                agent_id=agent.id,
                conversation_id=conversation.id,
                active=True,
                auto_respond=kind == 1,
            )
            if kind == 0:
                triggers.create(
                    agent_id=agent.id,
                    invocation_type="event",
                    event_source="conversation_message",
                )
                listening.add(agent.id)
            (auto if kind == 1 else silent if kind == 2 else set()).add(agent.id)

        queries = []
        real = InvocationTriggerManager.list

        def counted(self, *args, **kwargs):
            queries.append(kwargs)
            return real(self, *args, **kwargs)

        monkeypatch.setattr(InvocationTriggerManager, "list", counted)
        woken = _woken_seats(
            model_registry, SimpleNamespace(conversation_id=conversation.id)
        )
        assert len(queries) == 1
        found = {seat.agent_id: {t.agent_id for t in heard} for seat, heard in woken}
        assert set(found) == listening | auto
        assert all(found[a] == {a} for a in listening)
        assert all(found[a] == set() for a in auto)

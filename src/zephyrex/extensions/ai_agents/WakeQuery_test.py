# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which seated agents a conversation message wakes: one trigger query,
however many seats.

``_woken_seats`` runs on every message posted in a conversation with
agents in it, and read each seat's triggers with a query of its own. It
now reads them all at once."""

import uuid
from types import SimpleNamespace

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentManager,
    ConversationAgentManager,
    InvocationTriggerManager,
    _wakes_any,
    _woken_seats,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager

SEATS = 6


class TestWakeQuery(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    def test_one_trigger_query_wakes_the_right_seats(
        self, admin_a, model_registry, monkeypatch
    ):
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

    @pytest.mark.parametrize(
        "seat, trigger, wakes",
        [
            ({"auto_respond": True}, None, True),
            ({"auto_respond": False}, {}, True),
            ({"auto_respond": False}, None, False),
            ({"auto_respond": False}, {"enabled": False}, False),
            ({"auto_respond": True, "active": False}, None, False),
        ],
    )
    def test_the_one_row_answer_agrees_with_the_seats(
        self, admin_a, model_registry, seat, trigger, wakes
    ):
        def manager(cls):
            return cls(requester_id=admin_a.id, model_registry=model_registry)

        conversation = manager(ConversationManager).create(name="One row")
        seats = manager(ConversationAgentManager)
        for seated in seats.list(conversation_id=conversation.id):
            seats.delete(id=seated.id)
        agent = manager(AgentManager).create(name=f"Agent {uuid.uuid4()}")
        seats.create(
            **{"agent_id": agent.id, "conversation_id": conversation.id, "active": True}
            | seat
        )
        if trigger is not None:
            manager(InvocationTriggerManager).create(
                **{
                    "agent_id": agent.id,
                    "invocation_type": "event",
                    "event_source": "conversation_message",
                }
                | trigger
            )
        message = SimpleNamespace(conversation_id=conversation.id)
        assert _wakes_any(model_registry, message) is wakes
        assert bool(_woken_seats(model_registry, message)) is wakes

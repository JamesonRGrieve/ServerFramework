# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whoever opens a conversation sees that an agent is writing a reply in it:
read while a real turn runs, from inside its model call."""

import uuid
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents import AgentTurnExecutor as executor_module
from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    LONGEST_REPLY,
    AgentManager,
    InvocationInstanceManager,
    InvocationInstanceModel,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationManager,
    MessageManager,
)
from zephyrex.lib.DateTimeUtils import utc_now
from zephyrex.lib.Environment import env
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.logic.RootAccess import root_update
from zephyrex.testing.factories import add_user_to_team, create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

REPLYING = "/v1/invocation-instance/replying"


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestReplyBeingWritten(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    @pytest.fixture
    def teammate(self, server: Any, team_a: Any) -> Any:
        user = create_user(server)
        add_user_to_team(server, user.id, team_a.id, env("USER_ROLE_ID"))
        return user

    @pytest.fixture
    def told(self, monkeypatch: Any) -> List[Any]:
        """What the conversation's live feed was handed."""
        events: List[Any] = []
        monkeypatch.setattr(
            executor_module, "announce", lambda *event: events.append(event)
        )
        return events

    @pytest.fixture
    def message(self, admin_a: Any, teammate: Any, model_registry: Any) -> Any:
        """The teammate's, in admin_a's conversation."""
        conversations = ConversationManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        made = conversations.create(name=f"Chat {uuid.uuid4()}")
        conversations.add_participant(made.id, teammate.id)
        return ConversationManager(
            requester_id=teammate.id, model_registry=model_registry
        ).messages.create(conversation_id=made.id, content="Hello?")

    def _turn(self, owner: Any, model_registry: Any, message: Optional[Any]) -> Any:
        agent = AgentManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")
        return InvocationInstanceManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(
            agent_id=agent.id,
            trigger_message_id=message.id if message else None,
            payload="Hello?",
        )

    def _replying(self, server: Any, user: Any, conversation_id: str) -> List[Any]:
        response = server.get(f"{REPLYING}/{conversation_id}", headers=auth(user))
        assert response.status_code == 200, response.text
        replying: List[Any] = response.json()["replying"]
        return replying

    async def _run(
        self,
        turn: Any,
        owner: Any,
        model_registry: Any,
        during: Callable[[], Any],
        fails: bool = False,
    ) -> Any:
        """The turn run; what ``during`` read while its model was thinking."""
        seen: List[Any] = []

        async def chat(messages: Any, tools: Any) -> Dict[str, Any]:
            seen.append(await call_off_loop(during))
            if fails:
                raise HTTPException(status_code=502, detail="the model is gone")
            return {"message": {"role": "assistant", "content": "Done."}}

        summary = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=owner.id, chat_fn=chat
        ).run(turn.id)
        assert summary["status"] == ("failed" if fails else "succeeded")
        return seen[0]

    @pytest.mark.parametrize("fails", [False, True])
    async def test_a_participant_sees_the_reply_until_the_turn_ends(
        self, server, admin_a, teammate, message, told, model_registry, fails
    ):
        turn = self._turn(admin_a, model_registry, message)
        chat = message.conversation_id
        assert self._replying(server, teammate, chat) == []
        [reply] = await self._run(
            turn,
            admin_a,
            model_registry,
            lambda: self._replying(server, teammate, chat),
            fails,
        )
        assert (reply["agent_id"], reply["message_id"]) == (turn.agent_id, message.id)
        assert reply["since"]
        assert self._replying(server, teammate, chat) == []
        assert told == [
            (chat, "reply.started", message.id),
            (chat, "reply.ended", message.id),
        ]

    def test_a_reply_to_a_deleted_message_is_not_shown(
        self, server, admin_a, teammate, message, model_registry
    ):
        turn = self._turn(admin_a, model_registry, message)
        chat = message.conversation_id
        root_update(
            InvocationInstanceModel,
            model_registry,
            turn.id,
            status="running",
            started_at=utc_now(),
        )
        assert len(self._replying(server, teammate, chat)) == 1
        # By the conversation's owner, who may delete anyone's.
        MessageManager(requester_id=admin_a.id, model_registry=model_registry).delete(
            id=message.id
        )
        assert self._replying(server, teammate, chat) == []

    async def test_a_turn_on_no_message_is_no_reply(
        self, server, admin_a, message, told, model_registry
    ):
        turn = self._turn(admin_a, model_registry, None)
        seen = await self._run(
            turn,
            admin_a,
            model_registry,
            lambda: self._replying(server, admin_a, message.conversation_id),
        )
        assert (seen, told) == ([], [])

    def test_only_who_reads_the_conversation_is_told(self, server, admin_b, message):
        response = server.get(
            f"{REPLYING}/{message.conversation_id}", headers=auth(admin_b)
        )
        assert response.status_code == 404

    def test_a_turn_whose_server_died_is_not_shown_for_good(
        self, server, admin_a, message, model_registry
    ):
        turn = self._turn(admin_a, model_registry, message)

        def running_since(ago: timedelta) -> List[Any]:
            root_update(
                InvocationInstanceModel,
                model_registry,
                turn.id,
                status="running",
                started_at=utc_now() - ago,
            )
            return self._replying(server, admin_a, message.conversation_id)

        assert len(running_since(LONGEST_REPLY - timedelta(minutes=1))) == 1
        assert running_since(LONGEST_REPLY + timedelta(minutes=1)) == []

    def test_query_probes_flat_with_unrelated_data(
        self, server, admin_a, message, model_registry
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
        context.extra["conversation_id"] = message.conversation_id
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            model_registry.database_manager.engine,
            extension_tables(
                model_registry.database_manager.Base.metadata, "ai_agents"
            ),
        )


def _probe_replying(context: ProbeContext) -> Any:
    return context.server.get(
        f"{REPLYING}/{context.extra['conversation_id']}", headers=context.headers
    )


QUERY_PROBES = {"InvocationInstanceManager.replying_route": _probe_replying}

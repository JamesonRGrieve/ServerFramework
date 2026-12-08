# SPDX-License-Identifier: AGPL-3.0-or-later
"""Conversation abilities keep the event loop free, and the direct-message
lookup reads only its real candidates.

Regressions (ext audit E1, E3): the abilities were ``async def`` bodies that
called synchronous managers, so an agent awaiting one held its worker's
loop for every database round trip; and ``create_direct_message`` listed
every direct conversation the requester had before picking the one with the
other user, a read that grew with the requester's history."""

import inspect
import threading
import uuid
from typing import Any, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team, create_user

ABILITIES = (
    "list_conversations",
    "read_messages",
    "post_message",
    "start_direct_message",
    "add_participant",
    "remove_participant",
)


@pytest.mark.parametrize("name", ABILITIES)
def test_an_ability_runs_its_body_off_the_loop(name: str) -> None:
    ability = getattr(EXT_Conversations, name)
    assert inspect.iscoroutinefunction(ability), "callers await an ability"
    body = inspect.unwrap(ability)
    assert not inspect.iscoroutinefunction(
        body
    ), f"{name} is an async def body calling synchronous managers on the loop"


async def test_an_ability_reads_on_a_worker_thread(monkeypatch) -> None:
    seen: List[int] = []

    class _Conversations:
        def list(self) -> list:
            seen.append(threading.get_ident())
            return []

    monkeypatch.setattr(
        EXT_Conversations,
        "conversations",
        classmethod(lambda cls, requester_id: _Conversations()),
    )
    assert await EXT_Conversations.list_conversations("user-1") == []
    assert seen and seen[0] != threading.get_ident()


class TestDirectMessageLookup(ExtensionServerMixin):
    extension_class = EXT_Conversations

    def test_only_conversations_with_the_other_user_are_read(
        self, server, admin_b, monkeypatch
    ) -> None:
        registry = server.app.state.model_registry
        newcomer = create_user(server)
        team = create_team(server, newcomer.id, name=f"DM {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, admin_b.id, team.id, env("USER_ROLE_ID"))
        conversations = ConversationManager(
            requester_id=newcomer.id, model_registry=registry
        )
        for _ in range(5):
            conversations.create(name="Direct Message", is_group_chat=False)
        opened = conversations.create_direct_message(admin_b.id)["conversation"]

        listed: List[int] = []
        original = ConversationManager.list

        def counted(manager: Any, *args: Any, **kwargs: Any) -> Any:
            rows = original(manager, *args, **kwargs)
            listed.append(len(rows))
            return rows

        monkeypatch.setattr(ConversationManager, "list", counted)
        again = conversations.create_direct_message(admin_b.id)["conversation"]
        assert again.id == opened.id
        # The five direct conversations admin_b is not in are never read.
        assert listed == [1]

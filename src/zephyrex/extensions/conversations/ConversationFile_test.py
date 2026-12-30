# SPDX-License-Identifier: AGPL-3.0-or-later
"""Saving a conversation as a file and loading it again (AGInteractive #38):
what the file holds, and that nothing loaded passes for an account's words."""

import copy
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.conversations import ConversationFile as file_module
from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationManager,
    MessageManager,
)
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
    auth,
)

IMPORT = "/v1/conversation/import"

BOT = {"ref": "bot", "kind": "agent", "name": "Helper"}
FILE: Dict[str, Any] = {
    "format": "zephyrex.conversation",
    "version": 1,
    "conversation": {"name": "Old plans", "is_group_chat": True},
    "authors": [
        {"ref": "ada", "kind": "user", "name": "Ada Lovelace"},
        BOT,
    ],
    "messages": [
        {
            "ref": "1",
            "author": "ada",
            "content": "/plan the week",
            "written_at": "2020-05-01T10:00:00+02:00",
        },
        {"ref": "2", "author": "bot", "content": "Here it is", "parent": "1"},
        {
            "ref": "3",
            "author": "ada",
            "content": "Thanks",
            "parent": "2",
            "edited_at": "2020-05-01T09:00:00Z",
        },
    ],
}


class TestConversationFile(AcquaintedServer):
    def _manager(self, server: Any, user: Any) -> ConversationManager:
        return ConversationManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )

    def _load(self, server: Any, user: Any, file: Dict[str, Any]) -> Any:
        return server.post(IMPORT, json=file, headers=auth(user))

    def _loaded(self, server: Any, user: Any, file: Dict[str, Any] = FILE) -> str:
        response = self._load(server, user, file)
        assert response.status_code == 201, response.text
        assert response.json()["user_id"] == user.id
        return str(response.json()["id"])

    def _saved(self, server: Any, user: Any, conversation_id: str) -> Dict[str, Any]:
        response = server.get(
            f"/v1/conversation/{conversation_id}/export", headers=auth(user)
        )
        assert response.status_code == 200, response.text
        saved: Dict[str, Any] = response.json()
        return saved

    def _messages(self, server: Any, user: Any, conversation_id: str) -> List[Any]:
        found: List[Any] = self._manager(server, user).messages.recent(
            conversation_id, 100
        )
        return found

    def test_a_conversation_saved_by_a_participant(self, server, admin_a, user_b):
        manager = self._manager(server, admin_a)
        conversation = manager.create(name="Plans", is_group_chat=True)
        manager.add_participant(conversation.id, user_b.id)
        first = manager.messages.create(
            conversation_id=conversation.id, content="Hello"
        )
        self._manager(server, user_b).messages.create(
            conversation_id=conversation.id, content="Hi", parent_id=first.id
        )
        manager.messages.create_agent_message(
            conversation_id=conversation.id, content="Beep"
        )
        gone = manager.messages.create(conversation_id=conversation.id, content="Oops")
        manager.messages.create(
            conversation_id=conversation.id, content="After", parent_id=gone.id
        )
        manager.messages.delete(gone.id)

        saved = self._saved(server, user_b, conversation.id)

        assert (saved["format"], saved["version"]) == ("zephyrex.conversation", 1)
        assert saved["conversation"]["name"] == "Plans"
        assert [m["content"] for m in saved["messages"]] == [
            "Hello",
            "Hi",
            "Beep",
            "After",
        ]
        hello, hi, beep, after = saved["messages"]
        assert (hello["parent"], hi["parent"]) == (None, hello["ref"])
        assert after["parent"] is None  # what it answered is deleted
        assert hello["author"] == after["author"] != hi["author"]
        kinds = {author["ref"]: author["kind"] for author in saved["authors"]}
        assert [kinds[m["author"]] for m in saved["messages"]] == [
            "user",
            "user",
            "agent",
            "user",
        ]
        # Names only: no account's id or address leaves in a file.
        assert not any(author["imported"] for author in saved["authors"])
        text = str(saved)
        for private in (admin_a.id, user_b.id, admin_a.email, conversation.id):
            assert str(private) not in text

    def test_only_who_can_read_it_saves_it(self, server, admin_a, admin_b):
        conversation = self._manager(server, admin_a).create(name="Private")
        url = f"/v1/conversation/{conversation.id}/export"
        assert server.get(url, headers=auth(admin_b)).status_code == 404
        server.cookies.clear()
        assert server.get(url).status_code == 401
        assert server.post(IMPORT, json=FILE).status_code == 401

    def test_loaded_messages_say_they_were_loaded(self, server, admin_a):
        loaded = self._messages(server, admin_a, self._loaded(server, admin_a))
        assert [m.content for m in loaded] == [
            "/plan the week",
            "Here it is",
            "Thanks",
        ]
        assert [m.imported_author for m in loaded] == [
            "Ada Lovelace",
            "Helper",
            "Ada Lovelace",
        ]
        assert [m.user_id for m in loaded] == [admin_a.id, None, admin_a.id]
        assert [m.parent_id for m in loaded] == [None, loaded[0].id, loaded[1].id]
        assert loaded[0].written_at.replace(tzinfo=None).isoformat() == (
            "2020-05-01T08:00:00"
        )
        assert loaded[0].created_at.year > 2020
        assert loaded[2].edited_at is not None and loaded[1].edited_at is None

    def test_what_is_posted_next_follows_what_was_loaded(self, server, admin_a):
        conversation_id = self._loaded(server, admin_a)
        self._manager(server, admin_a).messages.create(
            conversation_id=conversation_id, content="Now"
        )
        last = self._messages(server, admin_a, conversation_id)[-1]
        assert (last.content, last.imported_author) == ("Now", None)

    def test_a_file_loaded_and_saved_says_the_same(self, server, admin_a):
        saved = self._saved(server, admin_a, self._loaded(server, admin_a))
        again = self._saved(server, admin_a, self._loaded(server, admin_a, saved))
        assert [a["name"] for a in saved["authors"]] == ["Ada Lovelace", "Helper"]
        assert all(a["imported"] for a in saved["authors"])
        for part in ("authors", "messages"):
            assert again[part] == saved[part]

    def test_a_loaded_agent_is_not_an_agent_of_this_server(self, server, admin_a):
        """One name, a loaded author and a real one: two authors, told apart
        by ``imported``, on a page shared with strangers too."""
        file = {**FILE, "authors": [FILE["authors"][0], {**BOT, "name": "Agent"}]}
        conversation_id = self._loaded(server, admin_a, file)
        self._manager(server, admin_a).messages.create_agent_message(
            conversation_id=conversation_id, content="Beep"
        )
        saved = self._saved(server, admin_a, conversation_id)
        agents = [a for a in saved["authors"] if a["name"] == "Agent"]
        assert [a["imported"] for a in agents] == [True, False]

    def test_nobody_posts_as_a_loaded_message(self, server, admin_a):
        conversation_id = self._loaded(server, admin_a)
        response = server.post(
            "/v1/message",
            json={
                "message": {
                    "conversation_id": conversation_id,
                    "content": "Forged",
                    "imported_author": "Grace Hopper",
                    "written_at": "2020-01-01T00:00:00Z",
                }
            },
            headers=auth(admin_a),
        )
        last = self._messages(server, admin_a, conversation_id)[-1]
        assert last.imported_author is None and last.written_at is None, response.text

    def test_loading_runs_none_of_the_hooks_of_posting(
        self, server, admin_a, monkeypatch
    ):
        """An agent answers a posted message, and a prompt command in it is
        expanded; both hang on ``MessageManager.create``."""

        def refuse(self: Any, **_: Any) -> Any:
            raise AssertionError("a loaded message was posted")

        monkeypatch.setattr(MessageManager, "create", refuse)
        self._loaded(server, admin_a)

    @pytest.mark.parametrize(
        "change",
        [
            {"version": 2},
            {"format": "chat"},
            {"authors": []},
            {"authors": FILE["authors"] + FILE["authors"][:1]},
            {"messages": FILE["messages"][1:]},
            {"messages": FILE["messages"] + FILE["messages"][:1]},
        ],
        ids=[
            "a later version",
            "another format",
            "an author not listed",
            "an author twice",
            "a reply to nothing",
            "a message twice",
        ],
    )
    def test_a_file_that_makes_no_sense(self, server, admin_a, change):
        file = {**copy.deepcopy(FILE), **change}
        before = len(self._manager(server, admin_a).list())
        assert self._load(server, admin_a, file).status_code == 422
        assert len(self._manager(server, admin_a).list()) == before

    def test_a_load_that_fails_leaves_nothing(self, server, admin_a, monkeypatch):
        def broken(*_: Any) -> Any:
            raise RuntimeError("the database went away")

        monkeypatch.setattr(file_module, "_rows", broken)
        manager = self._manager(server, admin_a)
        before = len(manager.list())
        with pytest.raises(RuntimeError):
            file_module.load(manager, file_module.ConversationFile.model_validate(FILE))
        assert len(self._manager(server, admin_a).list()) == before

    def test_too_long_to_save_is_said(self, server, admin_a, monkeypatch):
        conversation_id = self._loaded(server, admin_a)
        monkeypatch.setattr(file_module, "MAX_FILE_MESSAGES", 2)
        response = server.get(
            f"/v1/conversation/{conversation_id}/export", headers=auth(admin_a)
        )
        assert response.status_code == 409
        assert "up to 2 messages" in response.text

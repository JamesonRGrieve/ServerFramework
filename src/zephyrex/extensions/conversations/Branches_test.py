# SPDX-License-Identifier: AGPL-3.0-or-later
"""A conversation going on in another way: what each branch shows, who may
branch and switch, and that nothing outside a branch leaks into a share or a
saved file of it."""

from typing import Any, Dict, List, Optional

import pytest

from zephyrex.extensions.conversations import BLL_Conversations
from zephyrex.extensions.conversations.BLL_ConversationShares import (
    ConversationShareManager,
)
from zephyrex.extensions.conversations.BLL_Conversations import (
    ConversationBranchManager,
    ConversationManager,
)
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
    auth,
)
from zephyrex.testing.factories import current_if_match
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

BRANCHES = "/v1/conversation/branch"


class TestBranches(AcquaintedServer):
    def _manager(self, server: Any, user: Any) -> ConversationManager:
        return ConversationManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )

    @pytest.fixture
    def chat(self, server, admin_a, user_b) -> Any:
        """admin_a's conversation with user_b: one, two, three, by turns."""
        manager = self._manager(server, admin_a)
        made = manager.create(name="Plans", is_group_chat=True)
        manager.add_participant(made.id, user_b.id)
        for user, content in ((admin_a, "one"), (user_b, "two"), (admin_a, "three")):
            self._post(server, user, made.id, content)
        return made

    def _post(self, server: Any, user: Any, chat_id: str, content: str) -> Any:
        return self._manager(server, user).messages.create(
            conversation_id=chat_id, content=content
        )

    def _shown(
        self, server: Any, user: Any, chat_id: str, **params: Any
    ) -> Dict[str, Any]:
        response = server.get(
            f"/v1/conversation/{chat_id}/messages", params=params, headers=auth(user)
        )
        assert response.status_code == 200, response.text
        shown: Dict[str, Any] = response.json()
        return shown

    def _says(self, server: Any, user: Any, chat_id: str, **params: Any) -> List[str]:
        shown = self._shown(server, user, chat_id, **params)
        return [message["content"] for message in shown["messages"]]

    def _message(self, server: Any, user: Any, chat_id: str, content: str) -> str:
        """The id of the one that says ``content``, as shown now."""
        [found] = [
            message["id"]
            for message in self._shown(server, user, chat_id)["messages"]
            if message["content"] == content
        ]
        return str(found)

    def _rewrite(self, server: Any, user: Any, message_id: str, content: str) -> Any:
        return server.post(
            f"/v1/message/{message_id}/rewrite",
            json={"content": content},
            headers=auth(user),
        )

    def _rewritten(self, server: Any, user: Any, message_id: str, content: str) -> str:
        response = self._rewrite(server, user, message_id, content)
        assert response.status_code == 201, response.text
        return str(response.json()["branch_id"])

    def _switch(
        self, server: Any, user: Any, chat_id: str, branch_id: Optional[str]
    ) -> Any:
        url = f"/v1/conversation/{chat_id}"
        headers = auth(user)
        # Someone who cannot read the chat has no version of it to name.
        if server.get(url, headers=headers).status_code == 200:
            headers.update(current_if_match(server, url, headers))
        return server.put(
            f"{url}/branch", json={"branch_id": branch_id}, headers=headers
        )

    def test_rewriting_goes_on_from_there_and_keeps_the_old(
        self, server, admin_a, user_b, chat
    ):
        three = self._message(server, admin_a, chat.id, "three")
        branch = self._rewritten(server, admin_a, three, "THREE")
        self._post(server, user_b, chat.id, "four")
        now = self._shown(server, user_b, chat.id)
        assert now["branch_id"] == branch
        assert [m["content"] for m in now["messages"]] == [
            "one",
            "two",
            "THREE",
            "four",
        ]
        first = self._says(server, user_b, chat.id, branch_id="first")
        assert first == ["one", "two", "three"]

    def test_the_first_message_is_rewritten_too(self, server, admin_a, chat):
        one = self._message(server, admin_a, chat.id, "one")
        self._rewritten(server, admin_a, one, "ONE")
        assert self._says(server, admin_a, chat.id) == ["ONE"]

    def test_a_branch_of_a_branch(self, server, admin_a, chat):
        three = self._message(server, admin_a, chat.id, "three")
        outer = self._rewritten(server, admin_a, three, "THREE")
        four = self._post(server, admin_a, chat.id, "four")
        self._post(server, admin_a, chat.id, "five")
        self._rewritten(server, admin_a, four.id, "FOUR")
        assert self._says(server, admin_a, chat.id) == ["one", "two", "THREE", "FOUR"]
        # From a message further up, the branches since are left out.
        one = self._message(server, admin_a, chat.id, "one")
        self._rewritten(server, admin_a, one, "ONE")
        assert self._says(server, admin_a, chat.id) == ["ONE"]
        assert self._says(server, admin_a, chat.id, branch_id=outer) == [
            "one",
            "two",
            "THREE",
            "four",
            "five",
        ]

    def test_what_the_first_line_says_later_is_not_in_the_branch(
        self, server, admin_a, chat
    ):
        three = self._message(server, admin_a, chat.id, "three")
        branch = self._rewritten(server, admin_a, three, "THREE")
        assert self._switch(server, admin_a, chat.id, None).status_code == 200
        self._post(server, admin_a, chat.id, "later")
        assert self._says(server, admin_a, chat.id) == ["one", "two", "three", "later"]
        shown = self._says(server, admin_a, chat.id, branch_id=branch)
        assert shown == ["one", "two", "THREE"]

    def test_only_the_author_rewrites(self, server, user_b, admin_a, admin_b, chat):
        three = self._message(server, admin_a, chat.id, "three")
        assert self._rewrite(server, user_b, three, "mine").status_code == 403
        assert self._rewrite(server, admin_b, three, "mine").status_code == 404
        assert self._says(server, admin_a, chat.id) == ["one", "two", "three"]

    def test_a_participant_branches_and_switches_and_a_stranger_does_not(
        self, server, admin_a, admin_b, user_b, chat, monkeypatch
    ):
        one = self._message(server, admin_a, chat.id, "one")
        told: List[Any] = []
        monkeypatch.setattr(
            BLL_Conversations, "announce", lambda *event: told.append(event)
        )

        def branch(user: Any) -> Any:
            body = {"conversation_id": chat.id, "after_message_id": one}
            return server.post(
                BRANCHES, json={"conversation_branch": body}, headers=auth(user)
            )

        made = branch(user_b)
        assert made.status_code == 201, made.text
        branch_id = made.json()["conversation_branch"]["id"]
        assert self._says(server, admin_a, chat.id) == ["one"]
        assert self._switch(server, user_b, chat.id, None).status_code == 200
        assert told == [
            (chat.id, "branch.switched", branch_id),
            (chat.id, "branch.switched", chat.id),
        ]
        assert branch(admin_b).status_code in (403, 404)
        assert self._switch(server, admin_b, chat.id, branch_id).status_code == 404
        response = server.get(
            f"/v1/conversation/{chat.id}/messages", headers=auth(admin_b)
        )
        assert response.status_code == 404

    def test_another_conversations_branch_is_refused(self, server, admin_a, chat):
        other = self._manager(server, admin_a).create(name="Other")
        elsewhere = self._post(server, admin_a, other.id, "elsewhere")
        theirs = self._rewritten(server, admin_a, elsewhere.id, "ELSEWHERE")
        assert self._switch(server, admin_a, chat.id, theirs).status_code == 404
        response = server.get(
            f"/v1/conversation/{chat.id}/messages",
            params={"branch_id": theirs},
            headers=auth(admin_a),
        )
        assert response.status_code == 404
        for path, body in (
            (
                BRANCHES,
                {
                    "conversation_branch": {
                        "conversation_id": chat.id,
                        "after_message_id": elsewhere.id,
                    }
                },
            ),
            (
                "/v1/message",
                {
                    "message": {
                        "conversation_id": chat.id,
                        "content": "stray",
                        "branch_id": theirs,
                    }
                },
            ),
        ):
            refused = server.post(path, json=body, headers=auth(admin_a))
            assert refused.status_code in (404, 422), refused.text
        assert self._says(server, admin_a, chat.id) == ["one", "two", "three"]

    def test_pages_go_back_through_the_shared_messages(self, server, admin_a, chat):
        three = self._message(server, admin_a, chat.id, "three")
        self._rewritten(server, admin_a, three, "THREE")
        last = self._shown(server, admin_a, chat.id, limit=2)
        assert [m["content"] for m in last["messages"]] == ["two", "THREE"]
        assert last["earlier"] is True
        before = self._shown(
            server, admin_a, chat.id, limit=2, before=last["messages"][0]["id"]
        )
        assert [m["content"] for m in before["messages"]] == ["one"]
        assert before["earlier"] is False

    def test_a_branch_stays(self, server, admin_a, chat):
        three = self._message(server, admin_a, chat.id, "three")
        branch = self._rewritten(server, admin_a, three, "THREE")
        branches = ConversationBranchManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        )
        with pytest.raises(Exception) as refused:
            branches.delete(branch)
        assert getattr(refused.value, "status_code", None) == 405

    def test_a_conversation_has_so_many_branches(
        self, server, admin_a, chat, monkeypatch
    ):
        monkeypatch.setattr(BLL_Conversations, "MAX_BRANCHES", 1)
        three = self._message(server, admin_a, chat.id, "three")
        self._rewritten(server, admin_a, three, "THREE")
        assert self._rewrite(server, admin_a, three, "3").status_code == 409

    def test_a_share_never_shows_another_branch(self, server, admin_a, chat):
        """The owner shares what they see: a switch afterwards, or a branch
        there was already, shows a visitor nothing else."""
        registry = server.app.state.model_registry

        def share() -> str:
            shares = ConversationShareManager(
                requester_id=admin_a.id, model_registry=registry
            )
            return str(shares.share(chat.id).token)

        def visited(token: str) -> List[str]:
            server.cookies.clear()
            response = server.post("/v1/conversation/share/open", json={"token": token})
            assert response.status_code == 200, response.text
            return [m["content"] for m in response.json()["messages"]]

        first = share()
        three = self._message(server, admin_a, chat.id, "three")
        self._rewritten(server, admin_a, three, "THREE")
        second = share()
        assert visited(first) == ["one", "two", "three"]
        assert visited(second) == ["one", "two", "THREE"]
        assert self._switch(server, admin_a, chat.id, None).status_code == 200
        assert visited(second) == ["one", "two", "THREE"]

    def test_a_saved_file_holds_the_branch_it_is_on(self, server, admin_a, chat):
        three = self._message(server, admin_a, chat.id, "three")
        self._rewritten(server, admin_a, three, "THREE")
        saved = server.get(
            f"/v1/conversation/{chat.id}/export", headers=auth(admin_a)
        ).json()
        assert [m["content"] for m in saved["messages"]] == ["one", "two", "THREE"]

    def test_query_probes_flat_with_unrelated_data(self, server, admin_a, chat):
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        other = self._manager(server, admin_a).create(name="Rewritten often")
        three = self._message(server, admin_a, chat.id, "three")
        context = ProbeContext(
            server=server,
            user=admin_a,
            team=None,
            entity=None,
            headers=auth(admin_a),
        )
        context.extra.update(
            conversation_id=chat.id,
            branch_id=self._rewritten(server, admin_a, three, "THREE"),
            message_id=self._post(server, admin_a, other.id, "again").id,
        )
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "conversations"),
        )


def _probe_switch(context: ProbeContext) -> Any:
    url = f"/v1/conversation/{context.extra['conversation_id']}"
    version = current_if_match(context.server, url, context.headers)
    return context.server.put(
        f"{url}/branch",
        json={"branch_id": context.extra["branch_id"]},
        headers={**context.headers, **version},
    )


def _probe_messages(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/conversation/{context.extra['conversation_id']}/messages",
        headers=context.headers,
    )


def _probe_rewrite(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/message/{context.extra['message_id']}/rewrite",
        json={"content": "Another way"},
        headers=context.headers,
    )


QUERY_PROBES = {
    "ConversationManager.switch_branch_route": _probe_switch,
    "ConversationManager.messages_route": _probe_messages,
    "MessageManager.rewrite_route": _probe_rewrite,
}

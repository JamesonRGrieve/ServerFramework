# SPDX-License-Identifier: AGPL-3.0-or-later
"""Sharing a conversation by link: who may share, what a reader without an
account gets, and everything that ends it."""

from datetime import timedelta
from typing import Any, Dict, Iterator, Optional

import pytest
from fastapi import HTTPException

from zephyrex.extensions.conversations import BLL_ConversationShares
from zephyrex.extensions.conversations.BLL_ConversationShares import (
    SHARE_OPENS_PER_MINUTE,
    ConversationShareManager,
    ConversationShareModel,
)
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
    auth,
)
from zephyrex.lib.DateTimeUtils import utc_now
from zephyrex.lib.InboundSecurity import rate_limit_counter
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import live_row, root_delete, root_update
from zephyrex.testing.factories import current_if_match
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

SHARES = "/v1/conversation/share"


class TestConversationShares(AcquaintedServer):
    @pytest.fixture(autouse=True)
    def fresh_rate_limit(self) -> Iterator[None]:
        """Each test opens links as a new visitor would."""
        rate_limit_counter().reset()
        yield
        rate_limit_counter().reset()

    def _manager(self, server: Any, user: Any) -> ConversationManager:
        return ConversationManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )

    @pytest.fixture
    def conversation(self, server, admin_a, user_b) -> Any:
        """admin_a's conversation with user_b, a message from each."""
        manager = self._manager(server, admin_a)
        made = manager.create(name="Plans", is_group_chat=True)
        manager.add_participant(made.id, user_b.id)
        manager.messages.create(conversation_id=made.id, content="Hello")
        self._manager(server, user_b).messages.create(
            conversation_id=made.id, content="Hi"
        )
        return made

    def _share(self, server: Any, user: Any, conversation_id: str, **extra: Any) -> Any:
        return server.post(
            f"{SHARES}/new",
            json={"conversation_id": conversation_id, **extra},
            headers=auth(user),
        )

    def _shared(self, server: Any, user: Any, conversation_id: str) -> Dict[str, Any]:
        response = self._share(server, user, conversation_id)
        assert response.status_code == 201, response.text
        made: Dict[str, Any] = response.json()
        return made

    def _open(self, server: Any, token: str) -> Any:
        """As someone with no account: no token of ours, no cookie."""
        server.cookies.clear()
        return server.post(f"{SHARES}/open", json={"token": token})

    def _contents(self, server: Any, token: str) -> Optional[list]:
        response = self._open(server, token)
        if response.status_code == 404:
            return None
        assert response.status_code == 200, response.text
        return [message["content"] for message in response.json()["messages"]]

    def test_a_visitor_reads_it_and_learns_no_id(
        self, server, admin_a, user_b, conversation
    ):
        share = self._shared(server, admin_a, conversation.id)
        response = self._open(server, share["token"])
        assert response.status_code == 200, response.text
        assert response.json()["conversation"]["name"] == "Plans"
        assert [m["content"] for m in response.json()["messages"]] == ["Hello", "Hi"]
        for private in (admin_a.id, user_b.id, admin_a.email, conversation.id):
            assert str(private) not in response.text

    def test_only_the_owner_shares(
        self, server, admin_a, admin_b, user_b, conversation
    ):
        assert self._share(server, user_b, conversation.id).status_code == 403
        assert self._share(server, admin_b, conversation.id).status_code == 404
        server.cookies.clear()
        body = {"conversation_id": conversation.id}
        assert server.post(f"{SHARES}/new", json=body).status_code == 401

    def test_what_is_posted_later_is_not_shared(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        messages = self._manager(server, admin_a).messages
        messages.create(conversation_id=conversation.id, content="Private")
        assert self._contents(server, share["token"]) == ["Hello", "Hi"]

    def test_a_message_deleted_later_is_gone(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        messages = self._manager(server, admin_a).messages
        messages.delete(messages.recent(conversation.id, 10)[0].id)
        assert self._contents(server, share["token"]) == ["Hi"]

    def test_what_an_edit_says_later_is_not_shared(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        messages = self._manager(server, admin_a).messages
        first = messages.recent(conversation.id, 10)[0]
        messages.update(first.id, content="Rewritten")
        response = self._open(server, share["token"])
        assert "Rewritten" not in response.text
        edited, untouched = response.json()["messages"]
        assert (edited["content"], edited["withheld"]) == ("", True)
        assert (untouched["content"], untouched["withheld"]) == ("Hi", False)
        # Shared again, it is what the owner now shares.
        again = self._shared(server, admin_a, conversation.id)
        assert self._contents(server, again["token"]) == ["Rewritten", "Hi"]

    def test_a_username_is_not_shared(self, server, admin_a, conversation):
        registry = server.app.state.model_registry
        before = live_row(UserModel, registry, where=lambda db: [db.id == admin_a.id])
        assert before is not None
        nameless = {"display_name": None, "first_name": None, "last_name": None}
        root_update(
            UserModel, registry, admin_a.id, username="sign-in-half", **nameless
        )
        try:
            share = self._shared(server, admin_a, conversation.id)
            assert "sign-in-half" not in self._open(server, share["token"]).text
        finally:
            named = {field: getattr(before, field) for field in nameless}
            root_update(
                UserModel, registry, admin_a.id, username=before.username, **named
            )

    def test_one_share_is_opened_only_so_often(self, server, admin_a, conversation):
        """Whatever addresses its readers come from."""
        share = self._shared(server, admin_a, conversation.id)
        shares = ConversationShareManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        )
        for _ in range(SHARE_OPENS_PER_MINUTE):
            shares.open(share["token"])
        with pytest.raises(HTTPException) as refused:
            shares.open(share["token"])
        assert refused.value.status_code == 429

    def test_a_share_ends_by_itself_unless_told_not_to(
        self, server, admin_a, conversation
    ):
        left_out = self._shared(server, admin_a, conversation.id)
        assert left_out["expires_at"] is not None
        told = self._share(server, admin_a, conversation.id, expires_at=None)
        assert told.status_code == 201 and told.json()["expires_at"] is None

    def test_only_so_many_shares_at_once(
        self, server, admin_a, conversation, monkeypatch
    ):
        monkeypatch.setattr(BLL_ConversationShares, "MAX_SHARES", 2)
        first = self._shared(server, admin_a, conversation.id)
        self._shared(server, admin_a, conversation.id)
        assert self._share(server, admin_a, conversation.id).status_code == 409
        root_delete(
            ConversationShareModel,
            server.app.state.model_registry,
            where=lambda db: [db.id == first["id"]],
        )
        self._shared(server, admin_a, conversation.id)

    def test_the_token_is_kept_nowhere(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        row = live_row(
            ConversationShareModel,
            server.app.state.model_registry,
            where=lambda db: [db.id == share["id"]],
        )
        assert row is not None and row.token_hash not in (None, share["token"])
        listed = server.get(SHARES, headers=auth(admin_a))
        assert listed.status_code == 200, listed.text
        assert share["id"] in listed.text
        for secret in (share["token"], row.token_hash):
            assert str(secret) not in listed.text

    def test_others_neither_see_nor_end_a_share(
        self, server, admin_a, user_b, conversation
    ):
        share = self._shared(server, admin_a, conversation.id)
        url = f"{SHARES}/{share['id']}"
        assert server.get(url, headers=auth(user_b)).status_code == 404
        assert share["id"] not in server.get(SHARES, headers=auth(user_b)).text
        version = current_if_match(server, url, auth(admin_a))
        ended = server.delete(url, headers={**auth(user_b), **version})
        assert ended.status_code in (403, 404), ended.text
        assert self._contents(server, share["token"]) == ["Hello", "Hi"]

    def test_the_owner_ends_one_share_of_two(self, server, admin_a, conversation):
        ended = self._shared(server, admin_a, conversation.id)
        kept = self._shared(server, admin_a, conversation.id)
        url = f"{SHARES}/{ended['id']}"
        version = current_if_match(server, url, auth(admin_a))
        response = server.delete(url, headers={**auth(admin_a), **version})
        assert response.status_code == 204, response.text
        assert self._contents(server, ended["token"]) is None
        assert self._contents(server, kept["token"]) == ["Hello", "Hi"]

    def _shared_since(self, server: Any, user: Any, conversation_id: str) -> Any:
        response = server.get(f"{SHARES}/in/{conversation_id}", headers=auth(user))
        assert response.status_code == 200, response.text
        assert set(response.json()) == {"shared_since"}
        return response.json()["shared_since"]

    def test_every_participant_sees_that_it_is_shared(
        self, server, admin_a, admin_b, user_b, conversation, monkeypatch
    ):
        told: list = []
        monkeypatch.setattr(
            BLL_ConversationShares,
            "announce",
            lambda conversation_id, type, id: told.append((conversation_id, type, id)),
        )
        assert self._shared_since(server, user_b, conversation.id) is None
        first = self._shared(server, admin_a, conversation.id)
        since = self._shared_since(server, user_b, conversation.id)
        assert since is not None
        second = self._shared(server, admin_a, conversation.id)
        assert self._shared_since(server, user_b, conversation.id) == since
        assert self._shared_since(server, admin_a, conversation.id) == since
        for share in (first, second):
            url = f"{SHARES}/{share['id']}"
            version = current_if_match(server, url, auth(admin_a))
            ended = server.delete(url, headers={**auth(admin_a), **version})
            assert ended.status_code == 204, ended.text
        assert self._shared_since(server, user_b, conversation.id) is None
        assert told == [
            (conversation.id, kind, conversation.id)
            for kind in ["share.created"] * 2 + ["share.deleted"] * 2
        ]
        # Someone who cannot read the conversation learns nothing.
        stranger = server.get(f"{SHARES}/in/{conversation.id}", headers=auth(admin_b))
        assert stranger.status_code == 404

    def test_an_expired_share_is_not_reported(
        self, server, admin_a, user_b, conversation
    ):
        share = self._shared(server, admin_a, conversation.id)
        root_update(
            ConversationShareModel,
            server.app.state.model_registry,
            share["id"],
            expires_at=utc_now() - timedelta(seconds=1),
        )
        assert self._shared_since(server, user_b, conversation.id) is None

    def test_a_share_ends_when_its_time_is_up(self, server, admin_a, conversation):
        soon = (utc_now() + timedelta(hours=1)).isoformat()
        response = self._share(server, admin_a, conversation.id, expires_at=soon)
        assert response.status_code == 201, response.text
        share = response.json()
        assert self._contents(server, share["token"]) == ["Hello", "Hi"]
        root_update(
            ConversationShareModel,
            server.app.state.model_registry,
            share["id"],
            expires_at=utc_now() - timedelta(seconds=1),
        )
        assert self._contents(server, share["token"]) is None

    def test_a_time_already_past_is_refused(self, server, admin_a, conversation):
        past = (utc_now() - timedelta(minutes=1)).isoformat()
        response = self._share(server, admin_a, conversation.id, expires_at=past)
        assert response.status_code == 422, response.text

    def test_deleting_the_conversation_ends_it(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        self._manager(server, admin_a).delete(conversation.id)
        assert self._contents(server, share["token"]) is None
        # For good: the share itself is gone, not only what it showed.
        assert not live_row(
            ConversationShareModel,
            server.app.state.model_registry,
            where=lambda db: [db.id == share["id"]],
        )

    def test_an_inactive_owner_shares_nothing(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        registry = server.app.state.model_registry
        root_update(UserModel, registry, admin_a.id, active=False)
        try:
            assert self._contents(server, share["token"]) is None
        finally:
            root_update(UserModel, registry, admin_a.id, active=True)
        assert self._contents(server, share["token"]) == ["Hello", "Hi"]

    def test_every_refusal_reads_the_same(self, server, admin_a, conversation):
        share = self._shared(server, admin_a, conversation.id)
        self._manager(server, admin_a).delete(conversation.id)
        gone = self._open(server, share["token"])
        unknown = self._open(server, "no-such-token")
        assert gone.status_code == unknown.status_code == 404
        assert gone.json()["detail"] == unknown.json()["detail"]

    def test_a_visitor_cannot_try_tokens_without_end(self, server):
        answers = [self._open(server, f"guess-{n}").status_code for n in range(31)]
        assert answers[:30] == [404] * 30
        assert answers[30] == 429

    def test_a_share_is_made_only_by_sharing(self, server, admin_a, conversation):
        """The generic create would make one without a token or an owner
        check."""
        shares = ConversationShareManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        )
        with pytest.raises(Exception) as refused:
            shares.create(conversation_id=conversation.id)
        assert getattr(refused.value, "status_code", None) == 400

    def test_query_probes_flat_with_unrelated_data(self, server, admin_a, conversation):
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        context = ProbeContext(
            server=server,
            user=admin_a,
            team=None,
            entity=None,
            headers=auth(admin_a),
        )
        context.extra["conversation_id"] = conversation.id
        context.extra["token"] = self._shared(server, admin_a, conversation.id)["token"]
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "conversations"),
        )


def _probe_share(context: ProbeContext) -> Any:
    return context.server.post(
        f"{SHARES}/new",
        json={"conversation_id": context.extra["conversation_id"]},
        headers=context.headers,
    )


def _probe_open(context: ProbeContext) -> Any:
    return context.server.post(f"{SHARES}/open", json={"token": context.extra["token"]})


def _probe_shared(context: ProbeContext) -> Any:
    return context.server.get(
        f"{SHARES}/in/{context.extra['conversation_id']}", headers=context.headers
    )


QUERY_PROBES = {
    "ConversationShareManager.share_route": _probe_share,
    "ConversationShareManager.shared_route": _probe_shared,
    "ConversationShareManager.open_route": _probe_open,
}

# SPDX-License-Identifier: AGPL-3.0-or-later
"""GET /v1/<resource>/changes: the sync feed over AbstractBLLManager.changes.

Against a real server on conversations, which soft-delete: the owner sees
their deletion as a tombstone of ``id`` and ``deleted_at`` only; someone
else sees none of it; a bad ``since`` (or an unknown parameter) is a 422;
a live record comes as the LIST gives it, never with a write-only field.
A manager that scopes its own ``list`` gets no feed, so the generic VIEW
read never bypasses its scope."""

import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest
from fastapi.routing import iter_route_contexts
from pydantic import BaseModel, Field

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations
from zephyrex.pydantic2.fastapi.changes import serialize_live, serves_changes

ROUTE = "/v1/conversation/changes"
STEP_SECONDS = 0.02


def _auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _zulu(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class TestChangesRoute(ExtensionServerMixin):
    extension_class = EXT_Conversations

    @pytest.fixture
    def history(self, server: Any, admin_a: Any) -> Dict[str, Any]:
        """admin_a's three conversations, the second deleted last."""
        since = datetime.now(timezone.utc) - timedelta(seconds=1)
        manager = ConversationManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        )
        made = []
        for label in ("one", "two", "three"):
            made.append(
                manager.create(
                    name=f"{label} {uuid.uuid4().hex[:6]}", is_group_chat=True
                ).id
            )
            time.sleep(STEP_SECONDS)
        manager.delete(made[1])
        return {"since": since, "ids": made, "deleted": made[1]}

    @staticmethod
    def _feed(
        server: Any, user: Any, since: datetime, **params: Any
    ) -> List[Dict[str, Any]]:
        """Every change since ``since``, following ``next`` to the end."""
        entries: List[Dict[str, Any]] = []
        after: Optional[str] = None
        for _ in range(50):
            query = {"since": _zulu(since), **params}
            if after:
                query["after"] = after
            response = server.get(ROUTE, params=query, headers=_auth(user))
            assert response.status_code == 200, response.text
            body = response.json()
            entries.extend(body["changes"])
            after = body["next"]
            if after is None:
                return entries
        raise AssertionError("the feed never ended")

    @staticmethod
    def _id(entry: Dict[str, Any]) -> str:
        return entry["record"]["id"] if "record" in entry else entry["id"]

    def test_the_owner_sees_their_deletion_as_a_bare_tombstone(
        self, server, admin_a, history
    ):
        mine = [
            entry
            for entry in self._feed(server, admin_a, history["since"])
            if self._id(entry) in history["ids"]
        ]
        assert [self._id(entry) for entry in mine] == [
            history["ids"][0],
            history["ids"][2],
            history["deleted"],
        ]
        tombstone = mine[-1]
        assert set(tombstone) == {"id", "deleted_at"}
        assert tombstone["deleted_at"]
        for live in mine[:2]:
            assert set(live) == {"changed_at", "record"}
            assert live["record"]["name"]

    def test_a_live_record_is_as_the_list_gives_it(self, server, admin_a, history):
        listed = server.get(
            "/v1/conversation", params={"limit": 100}, headers=_auth(admin_a)
        )
        assert listed.status_code == 200, listed.text
        as_listed = next(
            item
            for item in listed.json()["conversations"]
            if item["id"] == history["ids"][0]
        )
        fed = next(
            entry
            for entry in self._feed(server, admin_a, history["since"])
            if self._id(entry) == history["ids"][0]
        )
        assert set(fed["record"]) == set(as_listed) - {"_links"}

    def test_paging_one_at_a_time_gives_the_same_feed(self, server, admin_a, history):
        whole = [self._id(e) for e in self._feed(server, admin_a, history["since"])]
        paged = [
            self._id(e) for e in self._feed(server, admin_a, history["since"], limit=1)
        ]
        assert paged == whole

    def test_someone_else_sees_none_of_it(self, server, admin_b, history):
        theirs = {
            self._id(entry) for entry in self._feed(server, admin_b, history["since"])
        }
        assert not theirs & set(history["ids"])

    @pytest.mark.parametrize(
        "params",
        [
            {"since": "yesterday"},
            {"since": "2026-13-01T00:00:00Z"},
            {"after": "not a cursor"},
            {"limit": "0"},
            {"limit": "501"},
            {"name__eq": "x"},
        ],
        ids=[
            "since-word",
            "since-month-13",
            "cursor",
            "limit-0",
            "limit-501",
            "filter",
        ],
    )
    def test_a_bad_parameter_is_a_422(self, server, admin_a, params):
        response = server.get(ROUTE, params=params, headers=_auth(admin_a))
        assert response.status_code == 422, response.text

    def test_an_offset_since_reads_as_its_utc_instant(self, server, admin_a, history):
        local = history["since"].astimezone(timezone(timedelta(hours=-6)))
        assert [self._id(e) for e in self._feed(server, admin_a, local)] == [
            self._id(e) for e in self._feed(server, admin_a, history["since"])
        ]

    def test_without_a_token_it_is_refused(self, server):
        assert server.get(ROUTE).status_code in (401, 403)

    def test_the_feed_is_reached_not_shadowed_by_get_by_id(self, server):
        paths = {
            context.path or str(getattr(context.route, "path", ""))
            for context in iter_route_contexts(server.app.routes)
        }
        assert ROUTE in paths
        assert "/v1/conversation/{id}" in paths
        # A manager that scopes its own list has no feed.
        assert "/v1/user/changes" not in paths


class _Secretive(BaseModel):
    id: str
    name: str
    api_key: Optional[str] = Field(None, exclude=True)


class _Network:
    class ResponsePlural(BaseModel):
        secretives: List[Dict[str, Any]]


def test_a_write_only_field_never_reaches_the_feed():
    """Even when the response model would pass it (a plain dict item), the
    write-only field is dropped by name."""
    shown = serialize_live(
        [{"id": "1", "name": "a", "api_key": "sk-live"}],
        manager=object(),
        network_model=_Network,
        target_model=_Secretive,
        resource_name_plural="secretives",
    )
    assert shown == [{"id": "1", "name": "a"}]


def test_a_manager_scoping_its_own_list_gets_no_feed():
    from zephyrex.extensions.billing.BLL_CostSummary import CostSummaryManager
    from zephyrex.logic.BLL_Auth.user import UserManager

    assert serves_changes(ConversationManager)
    assert not serves_changes(CostSummaryManager)
    assert not serves_changes(UserManager)
    assert not serves_changes(None)

    class _OwnFeed(CostSummaryManager):
        def changes(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
            raise NotImplementedError

    assert serves_changes(_OwnFeed)

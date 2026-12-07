# SPDX-License-Identifier: AGPL-3.0-or-later
"""Model event subscriptions: authenticated, and only what the subscriber
could read itself.

The app's ``/graphql`` websocket never connected (its context getter could
not be resolved for a websocket), so these subscriptions were never reached.
Behind it they took no requester and streamed every published payload as it
was, on a channel no publisher used. Now a subscription needs a requester
before it subscribes, and each event is re-read as the subscriber: a row it
cannot read is not delivered, and its restricted fields stay hidden.

Credentials come from the upgrade's headers or, for browsers, which cannot
set websocket headers, from the connection_init payload; never from the
query string. The end-to-end cases go through the app's websocket; the
delivery cases
run the resolver against an in-process bus (bus_test covers Valkey).
"""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, cast
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.lib.FieldACL import requires
from zephyrex.pydantic2.strawberry.manager import GraphQLManager

CURRENT = "graphql-transport-ws"


# --- through the app's websocket ---------------------------------------------


def _a_subscription(server) -> str:
    fields = server.app.state.model_registry.gql._schema.subscription_type.fields
    names: List[str] = sorted(name for name in fields if name != "noop")
    assert names, "the test app should expose model subscriptions"
    return names[0]


def _first_answer(server, headers=None, init=None, query=None) -> Dict[str, Any]:
    """The first answer to one operation over the app's websocket, sent with
    ``headers`` on the upgrade and ``init`` as the connection_init payload."""
    with server.websocket_connect(
        "/graphql", subprotocols=[CURRENT], headers=headers or {}
    ) as socket:
        hello: Dict[str, Any] = {"type": "connection_init"}
        if init is not None:
            hello["payload"] = init
        socket.send_json(hello)
        assert socket.receive_json()["type"] == "connection_ack"
        socket.send_json(
            {
                "id": "1",
                "type": "subscribe",
                "payload": {
                    "query": query or "subscription { %s }" % _a_subscription(server)
                },
            }
        )
        reply: Dict[str, Any] = socket.receive_json()
        return reply


def _assert_refused(answer: Dict[str, Any]) -> None:
    assert answer["type"] in ("next", "error"), answer
    payload = answer["payload"]
    errors = payload if answer["type"] == "error" else payload.get("errors")
    assert errors, answer
    assert answer["type"] == "error" or payload.get("data") is None, answer
    assert any("authenticate" in error["message"] for error in errors), answer


def test_a_subscription_without_credentials_is_refused(server):
    _assert_refused(_first_answer(server))


def test_a_subscription_with_an_invalid_token_is_refused(server):
    _assert_refused(_first_answer(server, {"Authorization": "Bearer not-a-token"}))


def test_a_subscription_with_a_revoked_token_is_refused(server):
    from zephyrex.testing.factories import create_user

    user = create_user(server)
    bearer = {"Authorization": f"Bearer {user.jwt}"}
    logout = server.post("/v1/user/logout", headers=bearer)
    assert logout.status_code in (200, 204), logout.text
    assert server.get("/v1/user", headers=bearer).status_code == 401

    _assert_refused(_first_answer(server, bearer))


# --- credentials in the connection_init payload ------------------------------
# Browsers cannot set websocket headers; the payload's Authorization or
# X-API-Key is checked exactly as the headers are.


def test_a_connection_init_without_credentials_is_refused(server):
    _assert_refused(_first_answer(server, init={}))


def test_a_connection_init_with_an_invalid_token_is_refused(server):
    _assert_refused(_first_answer(server, init={"Authorization": "Bearer nope"}))


def test_a_connection_init_with_a_revoked_token_is_refused(server):
    from zephyrex.testing.factories import create_user

    user = create_user(server)
    bearer = {"Authorization": f"Bearer {user.jwt}"}
    assert server.post("/v1/user/logout", headers=bearer).status_code in (200, 204)

    _assert_refused(_first_answer(server, init=bearer))


@pytest.mark.parametrize("key", ["Authorization", "authorization"])
def test_a_connection_init_token_authenticates_the_operation(server, key):
    # A query over the same websocket resolves its requester through the
    # same path a subscription does, and answers at once.
    from zephyrex.testing.factories import create_user

    user = create_user(server)
    answer = _first_answer(
        server, init={key: f"Bearer {user.jwt}"}, query="query { user { id } }"
    )
    assert answer["type"] == "next", answer
    assert answer["payload"].get("errors") is None, answer
    assert answer["payload"]["data"]["user"]["id"] == user.id


def test_the_same_query_without_credentials_is_refused(server):
    answer = _first_answer(server, init={}, query="query { user { id } }")
    assert answer["type"] in ("next", "error"), answer
    payload = answer["payload"]
    assert payload if answer["type"] == "error" else payload.get("errors"), answer


def test_a_token_in_the_query_string_is_not_read(server):
    from zephyrex.testing.factories import create_user

    user = create_user(server)
    with server.websocket_connect(
        f"/graphql?token={user.jwt}&authorization=Bearer%20{user.jwt}",
        subprotocols=[CURRENT],
    ) as socket:
        socket.send_json({"type": "connection_init"})
        assert socket.receive_json()["type"] == "connection_ack"
        socket.send_json(
            {
                "id": "1",
                "type": "subscribe",
                "payload": {"query": "subscription { %s }" % _a_subscription(server)},
            }
        )
        _assert_refused(socket.receive_json())


# --- delivery, against a connected bus ---------------------------------------


class _Row(BaseModel):
    id: str
    name: str
    secret: str = Field(..., json_schema_extra=requires("vault.read_secret"))
    at: datetime = datetime(2026, 1, 1, tzinfo=timezone.utc)


ROWS = {
    "seen": _Row(id="seen", name="mine", secret="s1"),
    "hidden": _Row(id="hidden", name="theirs", secret="s2"),
}


class _Requester:
    def __init__(self, requester_id: str) -> None:
        self.id = requester_id

    def has_permission(self, name: str) -> bool:
        return False


class _Column:
    def __eq__(self, other: object) -> Any:
        return ("id", other)


class _DB:
    id = _Column()
    calls: List[Dict[str, Any]] = []
    readable_deleted = {"seen"}

    @classmethod
    def list(cls, **kwargs: Any) -> List[str]:
        cls.calls.append(kwargs)
        _, wanted = kwargs["filters"][0]
        return [wanted] if wanted in cls.readable_deleted else []


class _RowManager:
    """Reads like a BLL manager: ``get`` refuses what the requester cannot
    read (404, as the row-level permission filter answers)."""

    Model = _Row
    DB = _DB

    def __init__(self, model_registry: Any = None, requester_id: Any = None) -> None:
        self.requester = _Requester(requester_id)

    def get(self, id: str, **kwargs: Any) -> _Row:
        if id != "seen":
            raise HTTPException(status_code=404, detail="not found")
        return ROWS[id]


def _graphql() -> GraphQLManager:
    registry = MagicMock()
    registry.model_relationships = []
    return GraphQLManager(model_registry=registry)


def _resolver(graphql: GraphQLManager, action: str):
    # A stand-in manager: only what the resolver reads (Model, get, DB).
    stand_in = cast(Any, _RowManager)
    graphql._add_subscription_resolver(f"row{action.title()}", stand_in, action)
    field = graphql._subscription_fields[f"row{action.title()}"]
    return field.base_resolver.wrapped_func


def _info(context: Dict[str, Any]) -> Any:
    return SimpleNamespace(context=context)


# A subscriber that connected with a bearer token still naming "u1": each
# delivery re-checks the credentials (c6fe8800), so a context with a cached
# requester and no credentials is refused.
LIVE_CONTEXT = {
    "requester_id": "u1",
    "request": SimpleNamespace(headers={"authorization": "Bearer t"}),
}


def _live(graphql: GraphQLManager) -> GraphQLManager:
    graphql._requester_from_credentials = (  # type: ignore[method-assign]
        lambda authorization, api_key, request: (
            "u1" if authorization == "Bearer t" else None
        )
    )
    return graphql


async def _first_event(graphql, action, publish) -> Dict[str, Any]:
    stream = _resolver(_live(graphql), action)(info=_info(dict(LIVE_CONTEXT)))
    pending = asyncio.ensure_future(stream.__anext__())
    channel = f"_rowmanager_{action}"
    for _ in range(100):
        if graphql.broadcast.subscribed(channel):
            break
        await asyncio.sleep(0.01)
    await publish()
    try:
        event: Dict[str, Any] = json.loads(await asyncio.wait_for(pending, timeout=10))
        return event
    finally:
        await stream.aclose()


def _run(body):
    """Run ``body`` with a fresh in-process bus as the worker's."""
    from zephyrex.pydantic2.strawberry import bus as bus_module

    async def main():
        previous, bus_module._bus = bus_module._bus, bus_module.SubscriptionBus()
        graphql = _graphql()
        await graphql.broadcast.connect()
        try:
            return await body(graphql)
        finally:
            await graphql.broadcast.close()
            bus_module._bus = previous

    return asyncio.run(main())


def test_without_a_requester_nothing_is_subscribed():
    async def body(graphql):
        stream = _resolver(graphql, "created")(info=_info({}))
        with pytest.raises(Exception, match="authenticate"):
            await stream.__anext__()
        assert not graphql.broadcast.subscribed("_rowmanager_created")

    _run(body)


def test_a_created_row_the_subscriber_cannot_read_is_not_delivered():
    async def body(graphql):
        async def publish():
            for row in (ROWS["hidden"], ROWS["seen"]):
                await graphql._publish_mutation_event(
                    "_rowmanager", "created", "create", result=row
                )

        return await _first_event(graphql, "created", publish)

    event = _run(body)
    # "hidden" was published first and skipped; "seen" arrives with its
    # restricted field hidden, as a query would answer it.
    assert event["action"] == "created"
    assert event["data"]["id"] == "seen"
    assert event["data"]["name"] == "mine"
    assert event["data"]["secret"] is None


def test_a_deletion_is_delivered_only_when_the_subscriber_could_read_the_row():
    _DB.calls = []

    async def body(graphql):
        async def publish():
            for entity_id in ("hidden", "seen"):
                await graphql._publish_mutation_event(
                    "_rowmanager", "deleted", "delete", entity_id=entity_id
                )

        return await _first_event(graphql, "deleted", publish)

    assert _run(body) == {"action": "deleted", "id": "seen"}
    assert [call["requester_id"] for call in _DB.calls] == ["u1", "u1"]
    assert all(call["include_deleted"] for call in _DB.calls)


def test_an_unreadable_event_is_skipped():
    async def body(graphql):
        async def publish():
            await graphql.broadcast.publish("_rowmanager_created", "not json")
            await graphql._publish_mutation_event(
                "_rowmanager", "created", "create", result=ROWS["seen"]
            )

        return await _first_event(graphql, "created", publish)

    assert _run(body)["data"]["id"] == "seen"


def test_an_event_carries_the_id_only():
    # The whole row once went on the bus, restricted fields and secrets
    # included; as model_dump() its datetime also failed json.dumps, and the
    # swallowed error meant no created or updated event was ever published.
    async def body(graphql):
        async with graphql.broadcast.subscribe("x_created") as messages:
            await graphql._publish_mutation_event(
                "x", "created", "create", result=ROWS["seen"]
            )
            message = await asyncio.wait_for(messages.__anext__(), timeout=10)
            return json.loads(message)

    assert _run(body) == {"action": "created", "id": "seen"}


def test_publishers_and_subscriptions_share_the_channel():
    from zephyrex.pydantic2.strawberry.manager import _event_channel_base

    assert _event_channel_base(_RowManager) == "_rowmanager"


# --- liveness: credentials re-checked while subscribed -----------------------


def test_a_subscription_ends_once_its_credentials_stop_resolving(monkeypatch):
    from graphql import GraphQLError

    live = {"u1": True}
    monkeypatch.setattr(
        GraphQLManager,
        "_requester_from_credentials",
        lambda self, authorization, api_key, request: (
            "u1" if authorization == "Bearer t" and live["u1"] else None
        ),
    )
    context = {
        "requester_id": "u1",
        "request": SimpleNamespace(headers={"authorization": "Bearer t"}),
    }

    async def body(graphql):
        stream = _resolver(graphql, "created")(info=_info(context))
        first = asyncio.ensure_future(stream.__anext__())
        for _ in range(100):
            if graphql.broadcast.subscribed("_rowmanager_created"):
                break
            await asyncio.sleep(0.01)
        publish = graphql._publish_mutation_event
        await publish("_rowmanager", "created", "create", result=ROWS["seen"])
        delivered = json.loads(await asyncio.wait_for(first, timeout=10))

        live["u1"] = False  # the session is revoked, the user deactivated
        await publish("_rowmanager", "created", "create", result=ROWS["seen"])
        with pytest.raises(GraphQLError, match="no longer valid"):
            await asyncio.wait_for(stream.__anext__(), timeout=10)
        return delivered

    assert _run(body)["data"]["id"] == "seen"


def test_credentials_from_connection_init_are_rechecked_too(monkeypatch):
    graphql = _graphql()
    monkeypatch.setattr(
        GraphQLManager,
        "_requester_from_credentials",
        lambda self, authorization, api_key, request: (
            "u1" if authorization == "Bearer t" else None
        ),
    )
    by_payload = {"connection_params": {"Authorization": "Bearer t"}}
    assert graphql._still_authenticated(_info(by_payload), "u1")
    assert not graphql._still_authenticated(_info(by_payload), "u2")
    assert not graphql._still_authenticated(_info({"requester_id": "u1"}), "u1")


def test_a_logged_out_token_no_longer_resolves(server):
    from zephyrex.testing.factories import create_user

    graphql = GraphQLManager(server.app.state.model_registry)
    user = create_user(server)
    bearer = f"Bearer {user.jwt}"
    assert graphql._requester_from_credentials(bearer, None, None) == user.id

    server.post("/v1/user/logout", headers={"Authorization": bearer})
    assert graphql._requester_from_credentials(bearer, None, None) is None


def test_a_deleted_users_token_no_longer_resolves(server):
    from zephyrex.testing.factories import create_user, current_if_match

    graphql = GraphQLManager(server.app.state.model_registry)
    user = create_user(server)
    bearer = f"Bearer {user.jwt}"
    assert graphql._requester_from_credentials(bearer, None, None) == user.id

    headers = {"Authorization": bearer}
    current = current_if_match(server, "/v1/user", headers)
    deleted = server.delete("/v1/user", headers={**headers, **current})
    assert deleted.status_code in (200, 204), deleted.text
    assert graphql._requester_from_credentials(bearer, None, None) is None

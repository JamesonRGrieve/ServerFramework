# SPDX-License-Identifier: AGPL-3.0-or-later
"""GraphQL subscriptions speak ``graphql-transport-ws`` only.

The legacy ``graphql-ws`` subprotocol was accepted by default; nothing of
ours uses it, and it is where Strawberry's subscription advisories have
been (an authentication bypass, unbounded subscriptions). Both framework
mounts refuse it: the app's and ``ModelRegistry.attach_to_app``'s.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

LEGACY = "graphql-ws"
CURRENT = "graphql-transport-ws"


@pytest.fixture(scope="module")
def attached(server):
    app = FastAPI()
    server.app.state.model_registry.attach_to_app(app)
    return TestClient(app)


@pytest.fixture(params=["app", "attached"])
def client(request, server, attached):
    return server if request.param == "app" else attached


def test_the_legacy_subprotocol_is_refused(client):
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/graphql", subprotocols=[LEGACY]) as socket:
            socket.send_json({"type": "connection_init"})
            socket.receive_json()
    assert closed.value.code == 4406


def test_graphql_transport_ws_still_connects(client):
    with client.websocket_connect("/graphql", subprotocols=[CURRENT]) as socket:
        assert socket.accepted_subprotocol == CURRENT
        socket.send_json({"type": "connection_init"})
        assert socket.receive_json()["type"] == "connection_ack"

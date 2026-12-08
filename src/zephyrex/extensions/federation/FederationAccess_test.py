# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the federation serves with the operator's credentials (a GQL→REST
projection, a source it lifted itself) is served only to a signed-in
requester holding the minimum role (``FEDERATION_MINIMUM_ROLE``, default
admin); an upstream id is a GraphQL variable, never text in the query; and
a request's credential reaches the GraphQL context only as a hash, and
never the log."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, cast

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from zephyrex.extensions.federation.BLL_Federation_Bootstrap import (
    _id_argument_type,
    _ProviderMethodsSource,
    _synthesize_gql_external_model,
    install_external_federation_sync,
    minimum_role,
    projection_guard,
)
from zephyrex.extensions.federation.BLL_Federation_GQL import (
    MergedSchemaRegistry,
    ingest_apollo_sdl,
    project_gql_as_rest,
)
from zephyrex.extensions.federation.BLL_Federation_Typed import FederatedCall
from zephyrex.testing.factories import create_team, create_user

SDL = (
    "type User { id: ID! name: String }\n"
    "type Query { user(id: ID!): User }\n"
    "type Mutation { deleteEverything: Boolean }\n"
)


class _Transport:
    """The upstream, recording every document sent to it."""

    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    async def __call__(self, query: str, variables: Any = None) -> Any:
        self.sent.append({"query": query, "variables": variables})
        return {"data": {"user": {"id": "1"}, "deleteEverything": True}}


def _projected(model_registry: Any, role: str) -> tuple[TestClient, _Transport]:
    transport = _Transport()
    subgraph = MergedSchemaRegistry().register(
        name="probe",
        ingested=ingest_apollo_sdl(SDL),
        style="stitching",
        transport=transport,
    )
    app = FastAPI()
    app.state.model_registry = model_registry
    app.include_router(
        project_gql_as_rest(
            subgraph=subgraph,
            transport=transport,
            prefix="/federated/probe",
            dependencies=[projection_guard(role)],
        )
    )
    return TestClient(app), transport


def _bearer(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


@pytest.fixture
def team_admin(server: Any) -> Any:
    admin = create_user(server)
    create_team(server, admin.id, name="federation admins")
    return admin


class TestTheProjection:
    def test_an_anonymous_caller_is_refused_and_the_upstream_not_called(
        self, server: Any, model_registry: Any
    ) -> None:
        client, transport = _projected(model_registry, "admin")
        assert (
            client.get("/federated/probe/user", params={"id": "1"}).status_code == 401
        )
        assert client.post("/federated/probe/deleteEverything").status_code == 401
        assert transport.sent == []

    def test_a_user_below_the_minimum_role_is_refused(
        self, server: Any, model_registry: Any
    ) -> None:
        client, transport = _projected(model_registry, "admin")
        member = create_user(server)
        got = client.get(
            "/federated/probe/user", params={"id": "1"}, headers=_bearer(member)
        )
        assert got.status_code == 403
        posted = client.post(
            "/federated/probe/deleteEverything", headers=_bearer(member)
        )
        assert posted.status_code == 403
        assert transport.sent == []

    def test_an_administrator_is_served(
        self, server: Any, model_registry: Any, team_admin: Any
    ) -> None:
        client, transport = _projected(model_registry, "admin")
        got = client.get(
            "/federated/probe/user", params={"id": "1"}, headers=_bearer(team_admin)
        )
        assert got.status_code == 200, got.text
        assert len(transport.sent) == 1

    def test_the_operator_may_open_it_to_every_signed_in_user(
        self, server: Any, model_registry: Any
    ) -> None:
        client, _ = _projected(model_registry, "user")
        member = create_user(server)
        got = client.get(
            "/federated/probe/user", params={"id": "1"}, headers=_bearer(member)
        )
        assert got.status_code == 200, got.text

    def test_root_only_refuses_an_administrator(
        self, server: Any, model_registry: Any, team_admin: Any
    ) -> None:
        client, _ = _projected(model_registry, "root")
        got = client.get(
            "/federated/probe/user", params={"id": "1"}, headers=_bearer(team_admin)
        )
        assert got.status_code == 403


class TestTheMinimumRole:
    def test_the_default_is_admin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FEDERATION_MINIMUM_ROLE", raising=False)
        assert minimum_role() == "admin"

    def test_the_operator_chooses_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FEDERATION_MINIMUM_ROLE", "user")
        assert minimum_role() == "user"
        assert minimum_role("root") == "root"

    def test_an_unknown_value_admits_root_and_system_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FEDERATION_MINIMUM_ROLE", "everyone")
        assert minimum_role() == "root"


class TestALiftedSource:
    def test_a_user_below_its_role_does_not_find_it(
        self, server: Any, model_registry: Any, team_admin: Any
    ) -> None:
        source = _ProviderMethodsSource("probe", "admin")
        member = create_user(server)
        with pytest.raises(HTTPException) as refused:
            source.session(FederatedCall(model_registry, str(member.id)))
        assert refused.value.status_code == 404
        assert source.session(FederatedCall(model_registry, str(team_admin.id)))

    def test_a_create_is_served_only_when_the_descriptor_opts_in(self) -> None:
        from zephyrex.extensions.federation.BLL_Federation_Bootstrap_test import (
            _order_descriptor,
        )
        from zephyrex.pydantic2.registry import ModelRegistry

        def paths(allow_create: Optional[bool]) -> set:
            descriptor = _order_descriptor()
            descriptor["spec"] = copy.deepcopy(descriptor["spec"])
            descriptor["spec"]["paths"]["/orders"] = {
                "post": {"operationId": "create_order"}
            }
            if allow_create is not None:
                descriptor["allow_create"] = allow_create
            registry = ModelRegistry()
            install_external_federation_sync(
                model_registry=registry, providers=[], rest_descriptors=[descriptor]
            )
            _, manager = registry.external_models["OrderFederated"]
            app = FastAPI()
            app.include_router(manager.Router(registry))
            return set(app.openapi()["paths"])

        assert "/v1/federated/test_rest/order/create" not in paths(None)
        assert "/v1/federated/test_rest/order/create" in paths(True)


class TestTheUpstreamId:
    def test_an_id_is_a_variable_not_query_text(self) -> None:
        sent: List[Dict[str, Any]] = []

        class _Sync:
            @staticmethod
            def send_sync(**call: Any) -> Any:
                sent.append(call)
                return {"data": {"user": {"id": "1"}}}

        class User(BaseModel):
            id: str
            name: Optional[str] = None

        model: Any = _synthesize_gql_external_model(
            type_name="User",
            model_cls=User,
            transport=cast(Any, _Sync()),
            id_type="ID!",
        )
        injected = 'x") { id } secrets { value } other(id: "y'
        model.get_via_provider(None, injected)

        (call,) = sent
        assert injected not in call["query"]
        assert "secrets" not in call["query"]
        assert call["variables"] == {"id": injected}
        assert "$id: ID!" in call["query"] and "user(id: $id)" in call["query"]

    def test_the_variable_takes_the_upstream_argument_type(self) -> None:
        ingested = ingest_apollo_sdl(
            "type User { id: String! }\ntype Query { user(id: String!): User }\n"
        )
        assert _id_argument_type(ingested, "user") == "String!"
        assert _id_argument_type(ingested, "nothing") == "ID!"


class TestTheRequestCredential:
    def test_the_context_carries_a_hash(self) -> None:
        from zephyrex.app import credentials_hash

        hashed = credentials_hash("Bearer secret-token")
        assert hashed and "secret-token" not in hashed and len(hashed) == 64
        assert credentials_hash("") == ""

    def test_resolvers_never_see_the_credential(
        self, server: Any, admin_a: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The GraphQL context reaches every resolver and extension: it
        carries a hash that tells requesters apart, never the token."""
        import hashlib

        schema = server.app.state.model_registry.gql
        contexts: List[Any] = []
        execute = type(schema).execute

        async def capturing(self: Any, *args: Any, **kwargs: Any) -> Any:
            contexts.append(kwargs.get("context_value"))
            return await execute(self, *args, **kwargs)

        monkeypatch.setattr(type(schema), "execute", capturing)
        got = server.post(
            "/graphql",
            json={"query": "{ __typename }"},
            headers=_bearer(admin_a),
        )
        assert got.status_code == 200, got.text
        (context,) = contexts
        assert admin_a.jwt not in repr(context)
        assert (
            context["federation_credentials_hash"]
            == hashlib.sha256(f"Bearer {admin_a.jwt}".encode()).hexdigest()
        )

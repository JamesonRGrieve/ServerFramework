# SPDX-License-Identifier: AGPL-3.0-or-later
"""An API key limited to one agent: it asks that agent and does nothing
else. Keys are issued and used over HTTP, as a program would; the agent
answers from a real local model server."""

import uuid
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AgentManager,
    InvocationInstanceManager,
    ProviderInstanceAgentManager,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.ai_agents.PinnedInstances_test import (
    ModelServer,
    model_instance,
)
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

API_KEYS = "/v1/auth/api-keys"


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _probe_ask(context: ProbeContext) -> Any:
    reset_rate_limit_counts()
    asked = context.server.post(
        f"/v1/agent/{context.extra['agent']}/ask",
        json={"payload": "probe"},
        headers={"X-API-Key": context.extra["key"]},
    )
    assert asked.status_code == 200, asked.text
    return asked


QUERY_PROBES = {"AgentManager.ask_route": _probe_ask}


class TestKeysForOneAgent(ExtensionServerMixin):
    extension_class = EXT_AI_Agents
    with_optional_extensions = ("auth_api_keys",)

    @pytest.fixture(autouse=True)
    def fresh_counts(self) -> None:
        reset_rate_limit_counts()

    def _agent(self, owner: Any, model_registry: Any) -> Any:
        return AgentManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")

    def _thinking_agent(
        self, owner: Any, model_registry: Any, local_http_server: Any
    ) -> Any:
        """An agent that thinks on a local model server."""
        agent = self._agent(owner, model_registry)
        models = ModelServer(local_http_server, ["asked"])
        ProviderInstanceAgentManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(
            agent_id=agent.id,
            provider_instance_id=model_instance(
                model_registry, owner, models.base_url("asked")
            ).id,
        )
        return agent

    def _issue(self, server: Any, user: Any, **fields: Any) -> Any:
        return server.post(
            f"{API_KEYS}/issue", json={"name": "program", **fields}, headers=auth(user)
        )

    def _key(self, server: Any, user: Any, agent: Any) -> Dict[str, Any]:
        issued = self._issue(server, user, limited_to=f"agent:{agent.id}")
        assert issued.status_code == 200, issued.text
        key: Dict[str, Any] = issued.json()
        return key

    def _ask(self, server: Any, agent: Any, **headers: str) -> Any:
        return server.post(
            f"/v1/agent/{agent.id}/ask", json={"payload": "Hello?"}, headers=headers
        )

    def test_the_key_asks_its_agent(
        self, server, admin_a, model_registry, local_http_server
    ):
        agent = self._thinking_agent(admin_a, model_registry, local_http_server)
        key = self._key(server, admin_a, agent)
        asked = self._ask(server, agent, **{"X-API-Key": key["key"]})
        assert asked.status_code == 200, asked.text
        assert asked.json()["status"] == "succeeded"
        assert asked.json()["answer"] == "from asked"
        [turn] = InvocationInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).list(agent_id=agent.id)
        assert turn.id == asked.json()["invocation_instance_id"]
        assert (turn.user_id, turn.payload) == (admin_a.id, "Hello?")

    def test_the_key_does_nothing_else(self, server, admin_a, model_registry):
        agent, other = (self._agent(admin_a, model_registry) for _ in range(2))
        raw = self._key(server, admin_a, agent)["key"]
        for headers in (
            {"Authorization": f"Bearer {raw}"},
            {"Authorization": f"Bearer {raw}", "X-API-Key": raw},
            {"X-API-Key": raw},
        ):
            for method, path in (
                ("GET", "/v1/user"),
                ("GET", f"/v1/agent/{agent.id}"),
                ("GET", "/v1/agent"),
                ("POST", f"/v1/agent/{agent.id}/turn"),
                ("POST", f"{API_KEYS}/issue"),
            ):
                body = {} if method == "GET" else {"json": {"name": "more"}}
                refused = server.request(method, path, headers=headers, **body)
                assert refused.status_code == 401, (method, path, refused.text)
            graphql = server.post(
                "/graphql", json={"query": "{ agents { id } }"}, headers=headers
            )
            assert agent.id not in graphql.text
        assert self._ask(server, other, **{"X-API-Key": raw}).status_code == 401
        told = server.post(f"{API_KEYS}/validate", json={"api_key": raw})
        assert told.json()["valid"] is False

    def test_only_a_key_limited_to_the_agent_asks_it(
        self, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        whole = self._issue(server, admin_a).json()["key"]
        for headers in (
            {},
            {"X-API-Key": "nonsense"},
            {"X-API-Key": whole},
            {"Authorization": f"Bearer {whole}"},
            auth(admin_a),
        ):
            assert self._ask(server, agent, **headers).status_code == 401

    def test_a_revoked_key_asks_nothing_and_a_rotated_one_keeps_its_limit(
        self, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        old = self._key(server, admin_a, agent)
        rotated = server.post(
            f"{API_KEYS}/rotate", json={"key_id": old["id"]}, headers=auth(admin_a)
        )
        assert rotated.status_code == 200, rotated.text
        new = rotated.json()
        assert self._ask(server, agent, **{"X-API-Key": old["key"]}).status_code == 401
        assert self._ask(server, agent, **{"X-API-Key": new["key"]}).status_code == 200
        signed_in = server.get(
            "/v1/user", headers={"Authorization": f"Bearer {new['key']}"}
        )
        assert signed_in.status_code == 401
        shown = server.get(f"{API_KEYS}/{new['id']}", headers=auth(admin_a))
        assert f"agent:{agent.id}" in shown.text

    def test_a_key_is_for_who_may_change_the_agent(
        self, server, admin_a, admin_b, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        for limit in (
            f"agent:{agent.id}",
            f"agent:{uuid.uuid4()}",
            f"conversation:{agent.id}",
            "agent:",
            "agent",
            "",
        ):
            refused = self._issue(server, admin_b, limited_to=limit)
            assert refused.status_code == 422, (limit, refused.text)

    def test_a_key_is_replaced_only_while_its_agent_is_theirs(
        self, server, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        key = self._key(server, admin_a, agent)
        rotate = f"{API_KEYS}/rotate"

        def replace(held: Dict[str, Any]) -> Any:
            return server.post(
                rotate,
                json={"key_id": held["id"]},
                headers={**auth(admin_a), "If-Match": "*"},
            )

        replaced = replace(key)
        assert replaced.status_code == 200, replaced.text
        AgentManager(requester_id=admin_a.id, model_registry=model_registry).delete(
            agent.id
        )
        refused = replace(replaced.json())
        assert refused.status_code == 422, refused.text

    def test_a_limited_key_has_no_team(self, server, admin_a, team_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        refused = self._issue(
            server,
            admin_a,
            user_id=admin_a.id,
            team_id=team_a.id,
            limited_to=f"agent:{agent.id}",
        )
        assert refused.status_code == 422, refused.text

    def test_a_deleted_agents_key_starts_nothing(self, server, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        raw = self._key(server, admin_a, agent)["key"]
        AgentManager(requester_id=admin_a.id, model_registry=model_registry).delete(
            agent.id
        )
        refused = self._ask(server, agent, **{"X-API-Key": raw})
        assert refused.status_code in (403, 404), refused.text

    def test_query_probes_flat_with_unrelated_data(
        self, server, admin_a, model_registry, local_http_server
    ):
        agent = self._thinking_agent(admin_a, model_registry, local_http_server)
        key = self._key(server, admin_a, agent)["key"]
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        database = server.app.state.model_registry.database_manager
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=None,
                headers=auth(admin_a),
                extra={"agent": agent.id, "key": key},
            ),
            database.engine,
            extension_tables(database.Base.metadata, "ai_agents"),
        )

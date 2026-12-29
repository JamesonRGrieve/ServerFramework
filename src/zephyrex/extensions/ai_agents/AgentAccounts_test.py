# SPDX-License-Identifier: AGPL-3.0-or-later
"""Outside accounts connected to an agent: whose may be, and that the agent's
tools use no other at their provider. What a service then does with them is
``oauth_consumer``'s, tested there (``TestWhichAccount``)."""

import uuid
from typing import Any, Dict

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.AbilityInvoker import AbilityInvoker
from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    AbilityGrant,
    AgentAccountManager,
    AgentManager,
    InvocationInstanceManager,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer import OAuthIdentityManager
from zephyrex.extensions.oauth_consumer.ConnectedAccounts import may_use
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import create_user

LINKS = "/v1/agent-account"


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestAgentAccounts(ExtensionServerMixin):
    extension_class = EXT_AI_Agents
    with_optional_extensions = ("oauth_consumer",)

    @pytest.fixture
    def owner(self, server: Any) -> Any:
        return create_user(server)

    def _agent(self, owner: Any, model_registry: Any) -> Any:
        return AgentManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(name=f"Agent {uuid.uuid4()}")

    def _account(self, owner: Any, model_registry: Any, provider: str) -> Any:
        return OAuthIdentityManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(
            provider_instance_id=str(uuid.uuid4()),
            provider=provider,
            subject=uuid.uuid4().hex,
        )

    def _connect(self, server: Any, user: Any, agent: Any, account: Any) -> Any:
        return server.post(
            LINKS,
            json={"agent_account": {"agent_id": agent.id, "identity_id": account.id}},
            headers=auth(user),
        )

    def test_a_turn_knows_the_agents_accounts(self, server, owner, model_registry):
        agent = self._agent(owner, model_registry)
        google, other = (
            self._account(owner, model_registry, "google") for _ in range(2)
        )
        made = self._connect(server, owner, agent, google)
        assert made.status_code == 201, made.text
        assert made.json()["agent_account"]["provider"] == "google"
        turn = InvocationInstanceManager(
            requester_id=owner.id, model_registry=model_registry
        ).create(agent_id=agent.id)
        prepared, *_ = AgentTurnExecutor(
            model_registry=model_registry, requester_id=owner.id
        )._prepare_turn(turn)
        assert prepared.invoker.accounts == {"google": frozenset({google.id})}
        assert other.id not in prepared.invoker.accounts["google"]

    async def test_a_tool_runs_with_them_and_nothing_after_does(self, monkeypatch):
        def tried(account: str) -> bool:
            return may_use("google", account)

        monkeypatch.setattr(AbilityInvoker, "resolve", lambda self, grant: tried)
        invoker = AbilityInvoker(
            model_registry=None,
            requester_id="someone",
            accounts={"google": frozenset({"connected"})},
        )
        allowed = {
            "tried": AbilityGrant(
                ability_id="a",
                name="tried",
                extension="ai_agents",
                granted_by=str(env("SYSTEM_ID")),
            )
        }
        assert await invoker.invoke("tried", {"account": "connected"}, allowed) is True
        assert await invoker.invoke("tried", {"account": "other"}, allowed) is False
        assert may_use("google", "other")

    def test_the_provider_is_the_servers_to_say(self, server, owner, model_registry):
        agent = self._agent(owner, model_registry)
        account = self._account(owner, model_registry, "google")
        made = server.post(
            LINKS,
            json={
                "agent_account": {
                    "agent_id": agent.id,
                    "identity_id": account.id,
                    "provider": "microsoft",
                }
            },
            headers=auth(owner),
        )
        links = AgentAccountManager(
            requester_id=owner.id, model_registry=model_registry
        ).by_provider(agent.id)
        # Refused, or ignored: never kept.
        assert made.status_code in (201, 422), made.text
        assert "microsoft" not in links

    def test_an_unlinked_account_keeps_the_agent_off_the_others(
        self, server, owner, model_registry
    ):
        agent = self._agent(owner, model_registry)
        account = self._account(owner, model_registry, "google")
        assert self._connect(server, owner, agent, account).status_code == 201
        OAuthIdentityManager(
            requester_id=owner.id, model_registry=model_registry
        ).delete(id=account.id)
        assert AgentAccountManager(
            requester_id=owner.id, model_registry=model_registry
        ).by_provider(agent.id) == {"google": frozenset({account.id})}

    def test_only_an_account_of_the_agents_user_and_once(
        self, server, owner, model_registry
    ):
        agent = self._agent(owner, model_registry)
        stranger = create_user(server)
        theirs = self._account(stranger, model_registry, "google")
        assert self._connect(server, owner, agent, theirs).status_code == 404
        assert self._connect(server, stranger, agent, theirs).status_code == 404
        mine = self._account(owner, model_registry, "google")
        assert self._connect(server, owner, agent, mine).status_code == 201
        assert self._connect(server, owner, agent, mine).status_code == 409

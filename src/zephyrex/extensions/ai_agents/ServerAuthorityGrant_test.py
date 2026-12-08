# SPDX-License-Identifier: AGPL-3.0-or-later
"""An ability that takes no ``requester_id`` acts with the server's own
authority (its root rotation, its keys), not a user's.

Hole this closes: any signed-in user could create an agent, grant it such an
ability (``database.execute_sql``, ``crypto.send``) and run a turn, and the
tool ran on the operator's provider instances. Now only ROOT or SYSTEM may
grant one, checked when the grant is made and again at every use, so a grant
made before the rule is refused too. A few that only read public data or
compute stay open to anyone (marked ``authority="open"``).

The probe abilities stand in for a server-authority ability and a user one,
so these tests do not depend on which extension's abilities take a
requester; the grants, the catalog and the turn are the real ones."""

import uuid
from typing import Any, Dict, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents import AbilityInvoker as invoker_module
from zephyrex.extensions.ai_agents import BLL_AI_Agents as bll_module
from zephyrex.extensions.ai_agents.AbilityInvoker import (
    AbilityAccessDenied,
    AbilityInvoker,
)
from zephyrex.extensions.ai_agents.AgentTurnExecutor import (
    AgentTurnExecutor,
    ensure_ability,
)
from zephyrex.extensions.ai_agents.AgentTurnExecutor_test import (
    ScriptedChat,
    _text,
    _tool,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    ActivityManager,
    AgentAbilityManager,
    AgentManager,
    InvocationInstanceManager,
    tool_names,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.websearch.EXT_Websearch import EXT_Websearch
from zephyrex.lib.Environment import env

SERVER_PROBE = "server_authority_probe"
USER_PROBE = "user_probe"
# The probes are catalogued under a loaded extension, as a real ability is.
PROBE_EXTENSION = "ai"
RAN: list = []


async def _server_probe(statement: str = "select 1") -> Dict[str, Any]:
    """Run something with the server's authority."""
    RAN.append(statement)
    return {"ran": statement}


async def _user_probe(requester_id: str) -> Dict[str, Any]:
    """Do something for the requester."""
    return {"for": requester_id}


PROBES = {SERVER_PROBE: _server_probe, USER_PROBE: _user_probe}


@pytest.fixture
def probes(monkeypatch):
    """Resolve the probe abilities (and only them) as loaded abilities."""
    # The invoker module has always imported it; the agents' manager only
    # since the fix.
    real = invoker_module.loaded_ability

    def resolve(model_registry, extension, name):
        if extension == PROBE_EXTENSION and name in PROBES:
            return PROBES[name]
        return real(model_registry, extension, name)

    # raising=False: at the commit before the fix the agents' manager did
    # not look abilities up, and these tests must fail there on what they
    # check, not on their setup.
    monkeypatch.setattr(bll_module, "loaded_ability", resolve, raising=False)
    monkeypatch.setattr(invoker_module, "loaded_ability", resolve)
    RAN.clear()
    return resolve


def policy():
    """The policy's names, imported when a test runs (they are new)."""
    from zephyrex.extensions.ai_agents import AbilityInvoker as module

    return module


class TestPolicy:
    def test_a_user_ability_is_anyones_to_grant(self):
        assert policy().may_grant("someone", PROBE_EXTENSION, USER_PROBE, _user_probe)

    def test_a_server_ability_is_roots_or_systems_to_grant(self):
        assert not policy().may_grant(
            "someone", PROBE_EXTENSION, SERVER_PROBE, _server_probe
        )
        assert not policy().may_grant(
            None, PROBE_EXTENSION, SERVER_PROBE, _server_probe
        )
        assert policy().may_grant(
            env("ROOT_ID"), PROBE_EXTENSION, SERVER_PROBE, _server_probe
        )
        assert policy().may_grant(
            env("SYSTEM_ID"), PROBE_EXTENSION, SERVER_PROBE, _server_probe
        )

    def test_an_unresolved_ability_never_runs_so_is_not_refused_here(self):
        assert policy().may_grant("someone", PROBE_EXTENSION, "executor_only", None)

    @pytest.mark.parametrize("name", ["web_search", "fetch_page", "research"])
    def test_web_search_stays_open(self, name):
        method = getattr(EXT_Websearch, name)
        # The rule matters here: these act with the server's authority.
        assert not policy().acts_for_user(method)
        assert policy().may_grant("someone", "websearch", name, method)

    def test_open_is_named_one_by_one(self):
        """No wildcard: another ability of an open extension is not open."""
        assert not policy().may_grant(
            "someone", "websearch", "crawl_site", _server_probe
        )
        from zephyrex.extensions.AbstractExtensionProvider import is_open_ability
        from zephyrex.extensions.ai.EXT_AI import EXT_AI

        assert is_open_ability(EXT_AI.list_ai_models)
        assert not is_open_ability(EXT_AI.embed)


class TestServerAuthorityGrants(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    def _agent(self, user, model_registry):
        return AgentManager(requester_id=user.id, model_registry=model_registry).create(
            name=f"Agent {uuid.uuid4()}"
        )

    def _grant(self, requester_id, agent_id, name, model_registry):
        return AgentAbilityManager(
            requester_id=requester_id, model_registry=model_registry
        ).create(
            agent_id=agent_id,
            ability_id=ensure_ability(model_registry, name, PROBE_EXTENSION),
        )

    def _allowed(self, user, agent_id, model_registry):
        return tool_names(
            AgentAbilityManager(
                requester_id=user.id, model_registry=model_registry
            ).grants(agent_id)
        )

    def test_a_user_cannot_grant_a_server_ability(
        self, probes, admin_a, model_registry
    ):
        agent = self._agent(admin_a, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._grant(admin_a.id, agent.id, SERVER_PROBE, model_registry)
        assert refused.value.status_code == 403
        assert "server's authority" in refused.value.detail
        assert self._allowed(admin_a, agent.id, model_registry) == {}

    def test_a_user_still_grants_a_user_ability(self, probes, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        self._grant(admin_a.id, agent.id, USER_PROBE, model_registry)
        assert set(self._allowed(admin_a, agent.id, model_registry)) == {USER_PROBE}

    async def test_root_grants_one_and_it_runs(self, probes, admin_a, model_registry):
        agent = self._agent(admin_a, model_registry)
        self._grant(env("ROOT_ID"), agent.id, SERVER_PROBE, model_registry)
        allowed = self._allowed(admin_a, agent.id, model_registry)
        invoker = AbilityInvoker(
            model_registry=model_registry, requester_id=admin_a.id, agent_id=agent.id
        )
        assert [t["function"]["name"] for t in invoker.build_tools(allowed)] == [
            SERVER_PROBE
        ]
        assert await invoker.invoke(SERVER_PROBE, {}, allowed) == {"ran": "select 1"}

    def _grant_made_before_the_rule(self, user, agent_id, model_registry):
        """A user's grant of the server ability, as one made before grants
        were checked: the check is passed over while it is made."""
        with pytest.MonkeyPatch.context() as unchecked:
            unchecked.setattr(
                bll_module.AgentAbilityManager,
                "_refuse_server_authority",
                lambda self, ability: None,
                raising=False,
            )
            self._grant(user.id, agent_id, SERVER_PROBE, model_registry)

    async def test_a_grant_made_before_the_rule_is_refused_at_use(
        self, probes, admin_a, model_registry, monkeypatch
    ):
        warnings: List[str] = []
        real = invoker_module.logger

        class Recorder:
            def warning(self, message, *args, **kwargs):
                warnings.append(message % args if args else message)
                real.warning(message, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(real, name)

        monkeypatch.setattr(invoker_module, "logger", Recorder())
        agent = self._agent(admin_a, model_registry)
        self._grant_made_before_the_rule(admin_a, agent.id, model_registry)
        allowed = self._allowed(admin_a, agent.id, model_registry)
        assert allowed[SERVER_PROBE].granted_by == admin_a.id
        invoker = AbilityInvoker(
            model_registry=model_registry, requester_id=admin_a.id, agent_id=agent.id
        )
        assert invoker.build_tools(allowed) == []
        with pytest.raises(AbilityAccessDenied, match="administrator"):
            await invoker.invoke(SERVER_PROBE, {"statement": "drop"}, allowed)
        assert RAN == []
        # The log is loguru's: caplog sees it only where an earlier test set
        # up propagation, so the invoker's logger is read directly.
        warning = next(line for line in warnings if "refused" in line)
        assert agent.id in warning
        assert admin_a.id in warning
        assert f"{PROBE_EXTENSION}.{SERVER_PROBE}" in warning

    async def test_a_turn_tells_the_agent_and_carries_on(
        self, probes, admin_a, model_registry
    ):
        """In a turn the refusal is a tool result the model reads and an
        error activity, never a failed turn or a 500; the tool is not
        offered to the model at all."""
        agent = self._agent(admin_a, model_registry)
        self._grant_made_before_the_rule(admin_a, agent.id, model_registry)
        instance = InvocationInstanceManager(
            requester_id=admin_a.id, model_registry=model_registry
        ).create(agent_id=agent.id, payload="go")
        chat = ScriptedChat(
            [_tool(SERVER_PROBE, '{"statement": "drop"}'), _text("done")]
        )
        summary = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=admin_a.id, chat_fn=chat
        ).run(instance.id)
        assert summary["status"] == "succeeded"
        assert RAN == []
        assert chat.calls[0]["tools"] is None or all(
            t["function"]["name"] != SERVER_PROBE for t in chat.calls[0]["tools"]
        )
        told = chat.calls[1]["messages"][-1]
        assert told["role"] == "tool" and told["content"].startswith("Refused:")
        errors = [
            a
            for a in ActivityManager(
                requester_id=admin_a.id, model_registry=model_registry
            ).list(invocation_instance_id=instance.id)
            if a.parent_id is not None
        ]
        assert [a.title for a in errors] == [f"Denied: {SERVER_PROBE}"]

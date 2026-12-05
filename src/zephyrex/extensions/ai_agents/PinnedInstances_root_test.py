# SPDX-License-Identifier: AGPL-3.0-or-later
"""A ROOT-owned agent does not think on a deleted pinned instance.

A turn reads its pinned instances as the user it acts for: the agent's
owner, else whoever runs the turn. A lookup as ROOT also returns
soft-deleted rows, so when that user was ROOT (a server agent, or a turn
ROOT runs for an ownerless one), an instance deleted after it was pinned
still passed the "can the owner still see it" check and was thought on:
a deleted account kept spending.

The turns, the instances and the model server are the real ones, as in
``PinnedInstances_test``."""

from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_agents.AgentTurnExecutor import AgentTurnExecutor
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
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import ProviderInstanceManager


class TestRootPinnedInstances(ExtensionServerMixin):
    extension_class = EXT_AI_Agents

    @pytest.fixture
    def models(self, local_http_server: Any) -> Callable[[List[str]], ModelServer]:
        return lambda names: ModelServer(local_http_server, names)

    @pytest.fixture
    def root(self) -> Any:
        return SimpleNamespace(id=env("ROOT_ID"))

    async def _turn(self, agent: Any, root: Any, model_registry: Any) -> Dict[str, Any]:
        instance = InvocationInstanceManager(
            requester_id=root.id, model_registry=model_registry
        ).create(agent_id=agent.id, payload="Say who you are.")
        summary: Dict[str, Any] = await AgentTurnExecutor(
            model_registry=model_registry, requester_id=root.id
        ).run(instance.id)
        return summary

    def _pinned_agent(self, root: Any, model_registry: Any, *instances: Any) -> Any:
        agent = AgentManager(
            requester_id=root.id, model_registry=model_registry
        ).create(name="Server agent")
        pins = ProviderInstanceAgentManager(
            requester_id=root.id, model_registry=model_registry
        )
        for instance in instances:
            pins.create(agent_id=agent.id, provider_instance_id=instance.id)
        return agent

    async def test_a_deleted_pinned_instance_is_skipped_for_root(
        self, root, model_registry, models
    ):
        server = models(["gone", "kept"])
        gone = model_instance(model_registry, root, server.base_url("gone"))
        kept = model_instance(model_registry, root, server.base_url("kept"))
        agent = self._pinned_agent(root, model_registry, gone, kept)
        ProviderInstanceManager(
            requester_id=root.id, model_registry=model_registry
        ).delete(gone.id)
        outcome = await self._turn(agent, root, model_registry)
        assert outcome["status"] == "succeeded", outcome
        assert server.called() == ["kept"]

    async def test_only_deleted_pins_leave_root_nothing_to_think_on(
        self, root, model_registry, models
    ):
        server = models(["gone"])
        gone = model_instance(model_registry, root, server.base_url("gone"))
        agent = self._pinned_agent(root, model_registry, gone)
        ProviderInstanceManager(
            requester_id=root.id, model_registry=model_registry
        ).delete(gone.id)
        outcome = await self._turn(agent, root, model_registry)
        assert outcome["status"] == "failed"
        assert server.called() == []

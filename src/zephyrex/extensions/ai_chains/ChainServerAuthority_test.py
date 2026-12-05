# SPDX-License-Identifier: AGPL-3.0-or-later
"""A chain's ability step, like an agent's grant, may name an ability that
acts with the server's authority (no ``requester_id``) only when ROOT or
SYSTEM set it. Hole this closes: any user could put ``database.execute_sql``
in a chain of their own and run it on the operator's providers.

The probe stands in for such an ability; the steps, the catalog and the run
are the real ones."""

from typing import Any, Dict

import pytest
from fastapi import HTTPException

from zephyrex.extensions.ai_agents import AbilityInvoker as invoker_module
from zephyrex.extensions.ai_chains import BLL_AI_Chains as chains_module
from zephyrex.extensions.ai_chains.BLL_AI_Chains import ChainStepManager
from zephyrex.extensions.ai_chains.chain_fixtures_test import (
    ChainFixtures,
    ability_id,
)
from zephyrex.lib.Environment import env

PROBE_EXTENSION = "ai"
SERVER_PROBE = "chain_server_probe"
RAN: list = []


async def _server_probe(statement: str = "select 1") -> Dict[str, Any]:
    """Run something with the server's authority."""
    RAN.append(statement)
    return {"ran": statement}


@pytest.fixture
def probe(monkeypatch):
    real = invoker_module.loaded_ability

    def resolve(model_registry, extension, name):
        if (extension, name) == (PROBE_EXTENSION, SERVER_PROBE):
            return _server_probe
        return real(model_registry, extension, name)

    # raising=False: before the fix the chains' manager did not look
    # abilities up; these tests fail there on what they check.
    monkeypatch.setattr(chains_module, "loaded_ability", resolve, raising=False)
    monkeypatch.setattr(invoker_module, "loaded_ability", resolve)
    RAN.clear()


class TestChainServerAuthority(ChainFixtures):
    def _probe_step(self, user, model_registry, chain, **fields):
        return self._step(
            user,
            model_registry,
            chain,
            "probe",
            "ability",
            1,
            ability_id=ability_id(model_registry, PROBE_EXTENSION, SERVER_PROBE),
            arguments={"statement": "'drop'"},
            **fields,
        )

    def test_a_user_cannot_put_one_in_a_chain(self, probe, admin_a, model_registry):
        chain = self._chain(admin_a, model_registry)
        with pytest.raises(HTTPException) as refused:
            self._probe_step(admin_a, model_registry, chain)
        assert refused.value.status_code == 403
        assert "server's authority" in refused.value.detail

    def test_a_user_cannot_switch_a_step_to_one(self, probe, admin_a, model_registry):
        chain = self._chain(admin_a, model_registry)
        step = self._step(
            admin_a,
            model_registry,
            chain,
            "prompts",
            "ability",
            1,
            ability_id=ability_id(model_registry, "ai_prompts", "list_prompts"),
        )
        with pytest.raises(HTTPException) as refused:
            self._m(ChainStepManager, admin_a, model_registry).update(
                step.id,
                ability_id=ability_id(model_registry, PROBE_EXTENSION, SERVER_PROBE),
            )
        assert refused.value.status_code == 403

    async def test_roots_step_runs(self, probe, admin_a, model_registry):
        chain = self._chain(admin_a, model_registry)
        self._probe_step(env("ROOT_ID"), model_registry, chain, variable="out")
        run = await self._run(admin_a, model_registry, chain)
        assert run.status == "succeeded", run.error
        assert RAN == ["drop"]

    async def test_a_step_set_before_the_rule_does_not_run(
        self, probe, admin_a, model_registry
    ):
        chain = self._chain(admin_a, model_registry)
        with pytest.MonkeyPatch.context() as unchecked:
            unchecked.setattr(
                ChainStepManager,
                "_refuse_server_authority",
                lambda self, ability: None,
                raising=False,
            )
            self._probe_step(admin_a, model_registry, chain)
        run = await self._run(admin_a, model_registry, chain)
        assert (run.status, run.error_kind) == ("failed", "step")
        assert RAN == []
        [result] = self._results(admin_a, model_registry, run)
        assert "administrator" in result.error

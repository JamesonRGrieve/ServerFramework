# SPDX-License-Identifier: AGPL-3.0-or-later
"""The chain routes: generic CRUD for chains and steps, read-only runs and
step results, ``POST /v1/chain/{id}/run`` and ``POST /v1/chain-run/{id}/
cancel``. The old router imported a module that does not exist
(``extensions.chains.BLL_Chains``) and its execute route called methods no
manager had."""

from typing import Any, Dict

from zephyrex.extensions.ai_chains.chain_fixtures_test import ChainFixtures
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


def auth(user) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


# Query probes (zephyrex.testing.QueryProbes). The entity is the prober's
# chain (one ``set`` step) and, in ``extra``, a run of it.
def _probe_run(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/chain/{context.entity['id']}/run",
        json={"inputs": {"who": "Ada"}},
        headers=context.headers,
    )


def _probe_cancel(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/chain-run/{context.extra['run']['id']}/cancel",
        json={"reason": "probed"},
        headers=context.headers,
    )


RUN_PROBES = {"ChainManager.run_route": _probe_run}
CANCEL_PROBES = {"ChainRunManager.cancel_route": _probe_cancel}


class TestRoutes(ChainFixtures):
    def _create(self, server, user, path, key, body) -> Dict[str, Any]:
        response = server.post(path, json={key: body}, headers=auth(user))
        assert response.status_code == 201, response.text
        created: Dict[str, Any] = response.json()[key]
        return created

    def _chain_with_steps(self, server, user) -> Dict[str, Any]:
        chain = self._create(
            server, user, "/v1/chain", "chain", {"name": "Greeter", "max_steps": 10}
        )
        self._create(
            server,
            user,
            "/v1/chain-step",
            "chain_step",
            {
                "chain_id": chain["id"],
                "name": "greet",
                "kind": "set",
                "position": 1,
                "expression": "'hello ' + who",
                "variable": "greeting",
            },
        )
        return chain

    def test_run_a_chain_and_read_what_it_did(self, server, admin_a):
        chain = self._chain_with_steps(server, admin_a)
        ran = server.post(
            f"/v1/chain/{chain['id']}/run",
            json={"inputs": {"who": "Ada"}},
            headers=auth(admin_a),
        )
        assert ran.status_code == 200, ran.text
        run = ran.json()
        assert run["status"] == "succeeded"
        assert run["variables"]["greeting"] == "hello Ada"
        stored = server.get(f"/v1/chain-run/{run['id']}", headers=auth(admin_a))
        assert stored.status_code == 200, stored.text
        results = server.get(
            "/v1/chain-step-result",
            params={"chain_run_id": run["id"]},
            headers=auth(admin_a),
        )
        assert results.status_code == 200, results.text
        [result] = results.json()["chain_step_results"]
        assert result["step_name"] == "greet" and result["status"] == "succeeded"

    def _assert_flat(self, server, admin_a, probes) -> None:
        chain = self._chain_with_steps(server, admin_a)
        ran = server.post(
            f"/v1/chain/{chain['id']}/run",
            json={"inputs": {"who": "Ada"}},
            headers=auth(admin_a),
        )
        assert ran.status_code == 200, ran.text
        routes = [r for r in iter_custom_routes(server.app) if r.key in probes]
        assert {route.key for route in routes} == set(probes)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            probes,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=chain,
                headers=auth(admin_a),
                extra={"run": ran.json()},
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "ai_chains"),
        )

    def test_running_a_chain_reads_only_its_own_steps(self, server, admin_a):
        """A run reads its chain and that chain's steps, however many other
        chains, runs and results there are."""
        self._assert_flat(server, admin_a, RUN_PROBES)

    def test_cancelling_a_run_reads_only_that_run(self, server, admin_a):
        self._assert_flat(server, admin_a, CANCEL_PROBES)

    def test_no_one_else_runs_or_reads_a_chain(self, server, admin_a, admin_b):
        chain = self._chain_with_steps(server, admin_a)
        ran = server.post(
            f"/v1/chain/{chain['id']}/run", json={"inputs": {}}, headers=auth(admin_b)
        )
        assert ran.status_code in (403, 404), ran.text
        mine = server.post(
            f"/v1/chain/{chain['id']}/run",
            json={"inputs": {"who": "x"}},
            headers=auth(admin_a),
        ).json()
        assert (
            server.get(f"/v1/chain-run/{mine['id']}", headers=auth(admin_b)).status_code
            == 404
        )
        cancel = server.post(
            f"/v1/chain-run/{mine['id']}/cancel", json={}, headers=auth(admin_b)
        )
        assert cancel.status_code in (403, 404), cancel.text

    def test_runs_are_not_written_through_generic_routes(self, server, admin_a):
        chain = self._chain_with_steps(server, admin_a)
        forged = server.post(
            "/v1/chain-run",
            json={"chain_run": {"chain_id": chain["id"], "status": "succeeded"}},
            headers=auth(admin_a),
        )
        assert forged.status_code in (404, 405), forged.text
        planted = server.post(
            "/v1/chain-step-result",
            json={"chain_step_result": {"step_name": "x"}},
            headers=auth(admin_a),
        )
        assert planted.status_code in (404, 405), planted.text

    def test_a_failing_run_is_answered_not_raised(self, server, admin_a):
        chain = self._chain_with_steps(server, admin_a)
        ran = server.post(
            f"/v1/chain/{chain['id']}/run", json={"inputs": {}}, headers=auth(admin_a)
        )
        assert ran.status_code == 200, ran.text
        assert ran.json()["status"] == "failed"
        assert ran.json()["error_kind"] == "step"

    def test_bad_inputs_are_refused(self, server, admin_a):
        chain = self._chain_with_steps(server, admin_a)
        ran = server.post(
            f"/v1/chain/{chain['id']}/run",
            json={"inputs": {"not an identifier": 1}},
            headers=auth(admin_a),
        )
        assert ran.status_code == 422, ran.text

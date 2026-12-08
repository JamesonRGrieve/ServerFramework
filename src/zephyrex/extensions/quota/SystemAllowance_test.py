# SPDX-License-Identifier: AGPL-3.0-or-later
"""Item 19: where the quota extension is loaded, the operator's
system-scoped instances serve a user only with an allowance on the
extension, a live current-period quota row whose ability is the
extension's name or one of its "<extension>:" abilities, owned by the user,
a team they belong to, or them within it. Without one, the user's chain
holds no system instance, and naming one is a 404. ROOT, SYSTEM and the
server's own call are never gated. (Without the quota extension nothing is
gated: EXT_AI_as_user_test's chain still ends in the system instance.)"""

from __future__ import annotations

import os
import uuid
from typing import Any, Dict

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai.PRV_Anthropic import PRV_Anthropic_AI
from zephyrex.extensions.quota.BLL_Quota import derive_period_key
from zephyrex.extensions.quota.BLL_QuotaLedger import QuotaModel
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Providers import ProviderInstanceManager, ProviderManager
from zephyrex.testing.factories import add_user_to_team, create_team, create_user


class TestSystemInstancesNeedAnAllowance(ExtensionServerMixin):
    extension_class = EXT_AI

    @pytest.fixture(scope="module")
    def server(self, request):
        """The AI extension with the quota extension loaded beside it."""
        from conftest import CORE_COMPANION_EXTENSIONS

        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
        from zephyrex.testing.apps import build_for

        prepare_test_registry()
        worker = os.environ.get("PYTEST_XDIST_WORKER", "")
        names = ["ai", "quota"] + [
            c for c in CORE_COMPANION_EXTENSIONS if c not in ("ai", "quota")
        ]
        app = build_for(
            request,
            db_prefix=f"test.ai_quota.{worker}" if worker else "test.ai_quota",
            extensions=",".join(names),
        )
        return TestClient(app)

    @pytest.fixture
    def setup(self, server) -> Dict[str, Any]:
        registry = server.app.state.model_registry
        root = env("ROOT_ID")
        user = create_user(server)
        team = create_team(server, user.id, name=f"Allowance {uuid.uuid4().hex[:8]}")
        provider_id = (
            ProviderManager(model_registry=registry, requester_id=root)
            .get(name=PRV_Anthropic_AI.name)
            .id
        )

        def instance(owner: str, **fields: Any) -> str:
            return str(
                ProviderInstanceManager(model_registry=registry, requester_id=owner)
                .create(
                    name=f"allowance_{uuid.uuid4().hex[:8]}",
                    provider_id=provider_id,
                    api_key="k",
                    **fields,
                )
                .id
            )

        return {
            "registry": registry,
            "user": str(user.id),
            "team": str(team.id),
            "own": instance(str(user.id), scope="user"),
            "system": instance(root, scope="system"),
        }

    @staticmethod
    def _allow(registry: Any, ability: str = "ai", **owner: Any) -> Any:
        fields: Dict[str, Any] = {"period": "month", **owner}
        fields.setdefault("period_key", derive_period_key(fields["period"]))
        return QuotaModel.DB(registry.DB.manager.Base).create(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            return_type="dto",
            override_dto=QuotaModel,
            ability=ability,
            unit_limit=100,
            **fields,
        )

    @staticmethod
    def _chain(as_user: Any, instance_ids: Any = None) -> list:
        return EXT_AI._chain_for(
            EXT_AI.root, [PRV_Anthropic_AI.name], as_user, instance_ids
        )

    # -- no allowance ----------------------------------------------------------

    def test_without_an_allowance_no_system_instance_serves(self, setup) -> None:
        chain = self._chain(setup["user"])
        assert setup["own"] in chain
        assert setup["system"] not in chain

    def test_naming_a_system_instance_without_an_allowance_is_not_found(
        self, setup
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            self._chain(setup["user"], [setup["system"]])
        assert refused.value.status_code == 404

    @pytest.mark.parametrize(
        "ability",
        ["ai_tokens", "aiko", "email", "email:ai", "AI"],
    )
    def test_another_extensions_quota_is_no_allowance(self, setup, ability) -> None:
        self._allow(setup["registry"], ability, user_id=setup["user"])
        assert setup["system"] not in self._chain(setup["user"])

    def test_a_quota_of_another_period_is_no_allowance(self, setup) -> None:
        self._allow(setup["registry"], user_id=setup["user"], period_key="1999-01")
        assert setup["system"] not in self._chain(setup["user"])

    def test_a_deleted_quota_is_no_allowance(self, setup) -> None:
        registry = setup["registry"]
        row = self._allow(registry, user_id=setup["user"])
        QuotaModel.DB(registry.DB.manager.Base).delete(
            requester_id=env("ROOT_ID"), model_registry=registry, id=row.id
        )
        assert setup["system"] not in self._chain(setup["user"])

    def test_someone_elses_quota_is_no_allowance(self, setup, server) -> None:
        other = create_user(server)
        stranger_team = create_team(
            server, other.id, name=f"Other {uuid.uuid4().hex[:8]}"
        )
        self._allow(setup["registry"], user_id=str(other.id))
        self._allow(setup["registry"], team_id=str(stranger_team.id))
        self._allow(
            setup["registry"], user_id=setup["user"], team_id=str(stranger_team.id)
        )
        assert setup["system"] not in self._chain(setup["user"])

    def test_a_disabled_membership_carries_no_team_allowance(
        self, setup, server
    ) -> None:
        from zephyrex.logic.BLL_Auth import UserTeamModel

        registry = setup["registry"]
        member = create_user(server)
        add_user_to_team(server, member.id, setup["team"], env("USER_ROLE_ID"))
        self._allow(registry, team_id=setup["team"])
        assert setup["system"] in self._chain(str(member.id))
        db = UserTeamModel.DB(registry.DB.manager.Base)
        membership = db.list(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            user_id=str(member.id),
            team_id=setup["team"],
        )[0]
        db.update(
            requester_id=env("ROOT_ID"),
            model_registry=registry,
            id=membership["id"],
            new_properties={"enabled": False},
        )
        assert setup["system"] not in self._chain(str(member.id))

    # -- an allowance -----------------------------------------------------------

    @pytest.mark.parametrize("ability", ["ai", "ai:complete"])
    def test_the_users_own_allowance(self, setup, ability) -> None:
        self._allow(setup["registry"], ability, user_id=setup["user"])
        chain = self._chain(setup["user"])
        assert chain.index(setup["own"]) < chain.index(setup["system"])
        assert self._chain(setup["user"], [setup["system"]]) == [setup["system"]]

    def test_a_teams_allowance(self, setup) -> None:
        self._allow(setup["registry"], team_id=setup["team"])
        assert setup["system"] in self._chain(setup["user"])

    def test_an_allowance_within_a_team(self, setup) -> None:
        self._allow(setup["registry"], user_id=setup["user"], team_id=setup["team"])
        assert setup["system"] in self._chain(setup["user"])

    def test_a_billing_cycle_allowance_holds_whatever_its_key(self, setup) -> None:
        self._allow(
            setup["registry"],
            user_id=setup["user"],
            period="billing_cycle",
            period_key="cycle-7",
        )
        assert setup["system"] in self._chain(setup["user"])

    # -- never gated -------------------------------------------------------------

    @pytest.mark.parametrize("who", ["ROOT_ID", "SYSTEM_ID"])
    def test_the_server_is_never_gated(self, setup, who) -> None:
        assert setup["system"] in self._chain(env(who), [setup["system"]])

    def test_the_servers_own_call_is_never_gated(self, setup) -> None:
        assert self._chain(None, [setup["system"]]) == [setup["system"]]

    # -- has_allowance ---------------------------------------------------------

    def test_an_extension_name_is_matched_literally(self, setup) -> None:
        """An underscore is no wildcard: "a_b:x" is a_b's, "axb:x" is not."""
        from zephyrex.extensions.quota.BLL_QuotaLedger import has_allowance

        registry = setup["registry"]
        self._allow(registry, "axb:x", user_id=setup["user"])
        assert not has_allowance(registry, setup["user"], "a_b")
        self._allow(registry, "a_b:x", user_id=setup["user"])
        assert has_allowance(registry, setup["user"], "a_b")

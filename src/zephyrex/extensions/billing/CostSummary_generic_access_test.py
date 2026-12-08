# SPDX-License-Identifier: AGPL-3.0-or-later
"""A cost summary is its tenant's (a team, or a user's own account), written
by the roll-up alone (the model is ``server_written``). CostSummaryManager holds its routes to that; these
pin the generic table layer under it, which any server code calling
``CostSummaryModel.DB`` with a user's id goes through: a user unrelated to
the tenant creates no summary for it, and reads, changes and removes none
of the roll-up's."""

import uuid
from decimal import Decimal
from typing import Any, Dict

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.billing.BLL_CostSummary import CostSummaryModel
from zephyrex.extensions.billing.EXT_Billing import EXT_Billing
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import create_team, create_user


class TestCostSummaryTableIsTheTenants(ExtensionServerMixin):
    extension_class = EXT_Billing

    @pytest.fixture(autouse=True)
    def _decimals(self) -> None:
        # total_cost_usd is a String column; sqlite3 has no Decimal adapter.
        import sqlite3

        sqlite3.register_adapter(Decimal, str)

    @pytest.fixture
    def world(self, server: Any) -> Dict[str, Any]:
        registry = server.app.state.model_registry
        admin, stranger = create_user(server), create_user(server)
        team = create_team(server, admin.id, name=f"Spend {uuid.uuid4().hex[:8]}")
        db = CostSummaryModel.DB(registry.DB.manager.Base)
        row = db.create(
            requester_id=env("SYSTEM_ID"),
            model_registry=registry,
            return_type="dto",
            override_dto=CostSummaryModel,
            **self._fields(str(team.id)),
        )
        return {
            "registry": registry,
            "db": db,
            "stranger": str(stranger.id),
            "team_id": str(team.id),
            "row_id": str(row.id),
        }

    @staticmethod
    def _fields(tenant_id: str, cost: str = "4.50") -> Dict[str, Any]:
        return {
            "tenant_id": tenant_id,
            "provider": "openai",
            "ability": "complete",
            "period": "month",
            "period_key": f"2026-{uuid.uuid4().hex[:8]}",
            "total_cost_usd": Decimal(cost),
            "call_count": 2,
        }

    @staticmethod
    def _cost(world: Dict[str, Any]) -> Any:
        row = world["db"].get(
            requester_id=env("ROOT_ID"),
            model_registry=world["registry"],
            return_type="db",
            id=world["row_id"],
        )
        return (str(row.total_cost_usd), row.deleted_at)

    def test_an_unrelated_user_writes_no_summary_for_a_team(self, world):
        with pytest.raises(HTTPException) as refused:
            world["db"].create(
                requester_id=world["stranger"],
                model_registry=world["registry"],
                **self._fields(world["team_id"], cost="0.01"),
            )
        assert refused.value.status_code in (403, 404), refused.value.detail
        assert (
            world["db"].count(
                requester_id=env("ROOT_ID"),
                model_registry=world["registry"],
                filters=[world["db"].tenant_id == world["team_id"]],
            )
            == 1
        )

    def test_an_unrelated_user_reads_none_of_the_roll_ups(self, world):
        with pytest.raises(HTTPException) as refused:
            world["db"].get(
                requester_id=world["stranger"],
                model_registry=world["registry"],
                id=world["row_id"],
            )
        assert refused.value.status_code in (403, 404), refused.value.detail
        assert (
            world["db"].list(
                requester_id=world["stranger"], model_registry=world["registry"]
            )
            == []
        )

    def test_an_unrelated_user_changes_and_removes_none_of_them(self, world):
        before = self._cost(world)
        with pytest.raises(HTTPException) as refused:
            world["db"].update(
                requester_id=world["stranger"],
                model_registry=world["registry"],
                id=world["row_id"],
                new_properties={"total_cost_usd": Decimal("0")},
            )
        assert refused.value.status_code in (403, 404), refused.value.detail
        with pytest.raises(HTTPException) as refused:
            world["db"].delete(
                requester_id=world["stranger"],
                model_registry=world["registry"],
                id=world["row_id"],
            )
        assert refused.value.status_code in (403, 404), refused.value.detail
        assert self._cost(world) == before

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cost summaries over the API, read-only: ROOT and SYSTEM read every
tenant's, a team admin their team's (and their own account's), anyone else
only their own account's; filters by tenant, period and period key; no
write gets through, the roll-up stays the only writer."""

import uuid
from decimal import Decimal
from typing import Any, Dict, FrozenSet, List, Optional

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.billing.BLL_CostSummary import CostSummaryModel
from zephyrex.extensions.billing.EXT_Billing import EXT_Billing
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import create_user

ROUTE = "/v1/cost_summary"


def _auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _rows(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The listed rows, whatever the plural key is named."""
    lists = [v for v in body.values() if isinstance(v, list)]
    assert len(lists) == 1, body
    return lists[0]


def _ids(rows: List[Any]) -> FrozenSet[str]:
    return frozenset(
        str(r["id"] if isinstance(r, dict) else getattr(r, "id")) for r in rows
    )


class TestCostSummaryRoutes(ExtensionServerMixin):
    extension_class = EXT_Billing

    @pytest.fixture(autouse=True)
    def _decimals(self) -> None:
        # total_cost_usd is a String column; sqlite3 has no Decimal adapter
        # (Postgres' driver does), so teach it str() as the roll-up tests do.
        import sqlite3

        sqlite3.register_adapter(Decimal, str)

    @pytest.fixture
    def key(self) -> str:
        """A period key no other test writes."""
        return f"2026-{uuid.uuid4().hex[:8]}"

    def _seed(
        self,
        model_registry: Any,
        tenant_id: str,
        period_key: str,
        period: str = "month",
        provider: str = "openai",
        cost: str = "1.25",
    ) -> str:
        db = CostSummaryModel.DB(model_registry.DB.manager.Base)
        row = db.create(
            requester_id=env("SYSTEM_ID"),
            model_registry=model_registry,
            return_type="dto",
            override_dto=CostSummaryModel,
            tenant_id=tenant_id,
            provider=provider,
            ability="complete",
            period=period,
            period_key=period_key,
            total_cost_usd=Decimal(cost),
            call_count=3,
        )
        return str(row.id)

    def _listed(
        self, server: Any, user: Any, period_key: str, **params: str
    ) -> FrozenSet[str]:
        response = server.get(
            ROUTE, headers=_auth(user), params={"period_key": period_key, **params}
        )
        assert response.status_code == 200, response.text
        return _ids(_rows(response.json()))

    def _as(self, model_registry: Any, requester_id: str) -> Any:
        from zephyrex.extensions.billing.BLL_CostSummary import CostSummaryManager

        return CostSummaryManager(
            model_registry=model_registry, requester_id=requester_id
        )

    # -- the routes ---------------------------------------------------------

    def test_the_routes_are_read_only(self, server: Any) -> None:
        paths = server.app.openapi()["paths"]
        mine = {p: ops for p, ops in paths.items() if p.startswith(ROUTE)}
        assert mine, "no cost summary routes"
        gets = {p for p, ops in mine.items() if "get" in ops}
        writes = {(m, p) for p, ops in mine.items() for m in ops if m != "get"}
        assert ROUTE in gets and len(gets) == 2  # the list, and one by id
        assert writes == {("post", f"{ROUTE}/search")}

    # -- who sees what ------------------------------------------------------

    @pytest.mark.parametrize("requester", ["ROOT_ID", "SYSTEM_ID"])
    def test_root_and_system_read_every_tenant(
        self, model_registry: Any, key: str, requester: str
    ) -> None:
        seeded = {
            self._seed(model_registry, tenant, key)
            for tenant in ("team-x", "team-y", "someone")
        }
        manager = self._as(model_registry, env(requester))
        db = manager.DB
        listed = manager.list(filters=[db.period_key == key])
        assert _ids(listed) == seeded
        assert manager.count(period_key=key) == 3

    def test_a_team_admin_reads_their_teams_and_their_own(
        self, server: Any, model_registry: Any, admin_a: Any, team_a: Any, key: str
    ) -> None:
        team = self._seed(model_registry, team_a.id, key)
        own = self._seed(model_registry, admin_a.id, key)
        self._seed(model_registry, "another-team", key)
        self._seed(model_registry, create_user(server).id, key)
        assert self._listed(server, admin_a, key) == {team, own}
        assert self._as(model_registry, admin_a.id).count(period_key=key) == 2

    def test_another_teams_admin_reads_none_of_it(
        self,
        server: Any,
        model_registry: Any,
        admin_b: Any,
        team_a: Any,
        team_b: Any,
        key: str,
    ) -> None:
        self._seed(model_registry, team_a.id, key)
        theirs = self._seed(model_registry, team_b.id, key)
        assert self._listed(server, admin_b, key) == {theirs}

    def test_a_plain_member_reads_only_their_own(
        self, server: Any, model_registry: Any, user_b: Any, team_b: Any, key: str
    ) -> None:
        self._seed(model_registry, team_b.id, key)
        own = self._seed(model_registry, user_b.id, key)
        assert self._listed(server, user_b, key) == {own}

    def test_a_user_cannot_read_another_users_own_spend(
        self, server: Any, model_registry: Any, key: str
    ) -> None:
        a, b = create_user(server), create_user(server)
        own = self._seed(model_registry, a.id, key)
        theirs = self._seed(model_registry, b.id, key)
        assert self._listed(server, a, key) == {own}
        assert self._listed(server, a, key, tenant_id=b.id) == frozenset()
        by_id = server.get(f"{ROUTE}/{theirs}", headers=_auth(a))
        assert by_id.status_code == 404
        assert b.id not in by_id.text
        found = server.post(
            f"{ROUTE}/search",
            json={"cost_summary": {"tenant_id": {"eq": b.id}}},
            headers=_auth(a),
        )
        assert found.status_code == 200, found.text
        assert _rows(found.json()) == []
        assert self._listed(server, b, key) == {theirs}

    def test_a_role_below_admin_reads_none_of_the_team(
        self, server: Any, model_registry: Any, mod_b: Any, team_b: Any, key: str
    ) -> None:
        self._seed(model_registry, team_b.id, key)
        assert self._listed(server, mod_b, key) == frozenset()

    def test_a_user_with_no_costs_gets_an_empty_list(
        self, server: Any, model_registry: Any, key: str
    ) -> None:
        self._seed(model_registry, "a-team", key)
        assert self._listed(server, create_user(server), key) == frozenset()

    def test_by_id_out_of_scope_is_404(
        self,
        server: Any,
        model_registry: Any,
        admin_a: Any,
        team_a: Any,
        team_b: Any,
        key: str,
    ) -> None:
        mine = self._seed(model_registry, team_a.id, key)
        theirs = self._seed(model_registry, team_b.id, key)
        ok = server.get(f"{ROUTE}/{mine}", headers=_auth(admin_a))
        assert ok.status_code == 200, ok.text
        assert str(mine) in ok.text
        assert Decimal(str(next(iter(ok.json().values()))["total_cost_usd"])) == (
            Decimal("1.25")
        )
        hidden = server.get(f"{ROUTE}/{theirs}", headers=_auth(admin_a))
        assert hidden.status_code == 404
        assert team_b.id not in hidden.text

    def test_a_deleted_summary_is_gone(
        self, server: Any, model_registry: Any, admin_a: Any, team_a: Any, key: str
    ) -> None:
        gone = self._seed(model_registry, team_a.id, key)
        db = CostSummaryModel.DB(model_registry.DB.manager.Base)
        db.delete(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            filters=[db.id == gone],
        )
        assert self._listed(server, admin_a, key) == frozenset()
        assert server.get(f"{ROUTE}/{gone}", headers=_auth(admin_a)).status_code == 404
        root = self._as(model_registry, env("ROOT_ID"))
        assert root.count(period_key=key) == 0

    def test_no_token_no_summaries(self, server: Any) -> None:
        assert server.get(ROUTE).status_code == 401

    # -- filters ------------------------------------------------------------

    def test_filters_by_tenant_period_and_key(
        self, server: Any, model_registry: Any, admin_a: Any, team_a: Any, key: str
    ) -> None:
        month = self._seed(model_registry, team_a.id, key, period="month")
        day = self._seed(model_registry, team_a.id, key, period="day")
        own = self._seed(model_registry, admin_a.id, key, period="month")
        other_key = self._seed(model_registry, team_a.id, f"{key}-b", period="month")

        # period is a Literal, which the list route takes in the operator
        # form only (a plain ?period= is not a generated filter).
        assert self._listed(server, admin_a, key, period__eq="month") == {month, own}
        assert self._listed(server, admin_a, key, period__eq="day") == {day}
        assert self._listed(server, admin_a, key, tenant_id=team_a.id) == {month, day}
        assert self._listed(server, admin_a, f"{key}-b") == {other_key}

        found = server.post(
            f"{ROUTE}/search",
            json={
                "cost_summary": {
                    "tenant_id": {"eq": team_a.id},
                    "period": {"eq": "month"},
                    "period_key": {"eq": key},
                }
            },
            headers=_auth(admin_a),
        )
        assert found.status_code == 200, found.text
        assert _ids(_rows(found.json())) == {month}

    def test_period_filters_by_neq_and_in(
        self, server: Any, model_registry: Any, admin_a: Any, team_a: Any, key: str
    ) -> None:
        day = self._seed(model_registry, team_a.id, key, period="day")
        week = self._seed(model_registry, team_a.id, key, period="week")
        month = self._seed(model_registry, team_a.id, key, period="month")

        assert self._listed(server, admin_a, key, period__neq="month") == {day, week}
        assert self._listed(server, admin_a, key, period__in="day,week") == {day, week}
        assert self._listed(server, admin_a, key, period__in="year") == frozenset()
        # A word outside the four periods is refused, naming them, rather
        # than matching all (the generic Literal rule, which replaced the
        # interim period transformer).
        refused = server.get(
            ROUTE,
            headers=_auth(admin_a),
            params={"period_key": key, "period__eq": "fortnight"},
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"]["allowed_values"] == [
            "day",
            "week",
            "month",
            "year",
        ]

        found = server.post(
            f"{ROUTE}/search",
            json={
                "cost_summary": {"period": {"eq": "week"}, "period_key": {"eq": key}}
            },
            headers=_auth(admin_a),
        )
        assert found.status_code == 200, found.text
        assert _ids(_rows(found.json())) == {week}

    def test_period_refuses_a_text_operator(
        self, server: Any, admin_a: Any, key: str
    ) -> None:
        # A text match on one of four words is refused, not quietly ignored
        # (which would list every period).
        response = server.get(
            ROUTE,
            headers=_auth(admin_a),
            params={"period_key": key, "period__inc": "mon"},
        )
        assert response.status_code == 422, response.text
        assert "period" in response.text

        searched = server.post(
            f"{ROUTE}/search",
            json={"cost_summary": {"period": {"sw": "w"}, "period_key": {"eq": key}}},
            headers=_auth(admin_a),
        )
        assert searched.status_code == 422, searched.text

    def test_cost_filters_as_a_number_however_written(
        self, server: Any, model_registry: Any, admin_a: Any, team_a: Any, key: str
    ) -> None:
        """``total_cost_usd`` is a Decimal held as text: ``?total_cost_usd=1.50``
        finds a stored 1.5 (as text they differ) and 1.51 does not match it."""
        half = self._seed(model_registry, team_a.id, key, cost="1.5")
        near = self._seed(model_registry, team_a.id, key, cost="1.51")

        for given in ("1.50", "1.5", "1.500"):
            assert self._listed(server, admin_a, key, total_cost_usd=given) == {half}
        assert self._listed(server, admin_a, key, total_cost_usd__eq="1.50") == {half}
        assert self._listed(server, admin_a, key, total_cost_usd="1.51") == {near}
        assert self._listed(server, admin_a, key, total_cost_usd__gt="1.5") == {near}

        refused = server.get(
            ROUTE,
            headers=_auth(admin_a),
            params={"period_key": key, "total_cost_usd": "lots"},
        )
        assert refused.status_code == 422, refused.text

    def test_the_manager_filters_period_as_a_value_or_a_dict(
        self, model_registry: Any, team_a: Any, key: str
    ) -> None:
        day = self._seed(model_registry, team_a.id, key, period="day")
        month = self._seed(model_registry, team_a.id, key, period="month")
        root = self._as(model_registry, env("ROOT_ID"))

        assert _ids(root.list(period_key=key, period={"eq": "day"})) == {day}
        assert root.count(period_key=key, period={"eq": "month"}) == 1
        assert _ids(root.list(period_key=key, period={"in": "day,month"})) == {
            day,
            month,
        }
        with pytest.raises(HTTPException) as refused:
            root.list(period_key=key, period={"sw": "d"})
        assert refused.value.status_code == 422

    def test_a_filter_cannot_widen_the_scope(
        self, server: Any, model_registry: Any, admin_a: Any, team_b: Any, key: str
    ) -> None:
        self._seed(model_registry, team_b.id, key)
        assert self._listed(server, admin_a, key, tenant_id=team_b.id) == frozenset()
        found = server.post(
            f"{ROUTE}/search",
            json={"cost_summary": {"tenant_id": {"eq": team_b.id}}},
            headers=_auth(admin_a),
        )
        assert found.status_code == 200, found.text
        assert _rows(found.json()) == []

    # -- writes -------------------------------------------------------------

    @pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
    def test_no_write_gets_through(
        self,
        server: Any,
        model_registry: Any,
        admin_a: Any,
        team_a: Any,
        key: str,
        method: str,
    ) -> None:
        row = self._seed(model_registry, team_a.id, key)
        body = {
            "cost_summary": {
                "tenant_id": team_a.id,
                "provider": "forged",
                "ability": "complete",
                "period": "month",
                "period_key": key,
                "total_cost_usd": "0",
            }
        }
        for path in (ROUTE, f"{ROUTE}/{row}"):
            response = server.request(method, path, json=body, headers=_auth(admin_a))
            assert response.status_code in (404, 405), (path, response.text)
        root = self._as(model_registry, env("ROOT_ID"))
        (kept,) = root.list(filters=[root.DB.period_key == key])
        assert kept.provider == "openai"
        assert Decimal(str(kept.total_cost_usd)) == Decimal("1.25")

    @pytest.mark.parametrize(
        "write",
        [
            lambda m, row: m.create(tenant_id="x"),
            lambda m, row: m.update(row, total_cost_usd=Decimal("0")),
            lambda m, row: m.delete(row),
            lambda m, row: m.batch_update([{"id": row}]),
            lambda m, row: m.batch_delete([row]),
        ],
    )
    def test_the_manager_writes_nothing_even_as_root(
        self, model_registry: Any, key: str, write: Any
    ) -> None:
        row = self._seed(model_registry, "a-team", key)
        with pytest.raises(HTTPException) as refused:
            write(self._as(model_registry, env("ROOT_ID")), row)
        assert refused.value.status_code == 405

    def test_the_roll_up_still_writes(self, model_registry: Any, key: str) -> None:
        from zephyrex.extensions.billing.BLL_CostSummaryService import (
            _make_default_upsert,
        )

        upsert = _make_default_upsert(model_registry, env("SYSTEM_ID"))
        created: Optional[str] = upsert(
            CostSummaryModel.Create(
                tenant_id="rolled",
                provider="openai",
                ability="complete",
                period="day",
                period_key=key,
                total_cost_usd=Decimal("0.5"),
                call_count=1,
            )
        )
        root = self._as(model_registry, env("ROOT_ID"))
        assert _ids(root.list(filters=[root.DB.period_key == key])) == {created}

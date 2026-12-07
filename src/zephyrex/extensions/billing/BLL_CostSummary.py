"""CostSummary model + roll-up aggregator (Item 84).

The audit log is the source of truth for per-request cost; this module
provides the day/week/month/year roll-up surface that powers fast
"how much did tenant X spend on provider Y last month?" queries.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, ClassVar, Dict, List, Literal, Optional, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field

from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    DateSearchModel,
    ModelMeta,
    NumericalSearchModel,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import server_side
from zephyrex.logic.RootAccess import live_rows
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType

PeriodLiteral = Literal["day", "week", "month", "year"]
_PERIOD_OPS = ("eq", "neq", "in")


class CostSummaryModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    """Aggregated per-tenant / per-provider / per-ability spend for a period."""

    tenant_id: str = Field(
        ..., description="Team or user id; matches RotationManager._tenant_id()"
    )
    provider: str = Field(..., description="Provider name (e.g. 'openai')")
    ability: str = Field(
        ..., description="Ability name; 'unknown' if the call was not labeled"
    )
    period: PeriodLiteral = Field(..., description="Aggregation window")
    period_key: str = Field(
        ..., description="Period bucket key, e.g. '2026-04-30' for daily"
    )
    total_cost_usd: Decimal = Field(
        ..., description="Sum of per-request cost rows in this bucket"
    )
    call_count: int = Field(0, description="Number of billable calls in this bucket")

    permission_references: ClassVar[List[str]] = ["meta_logging"]
    table_comment: ClassVar[str] = (
        "Daily/weekly/monthly cost roll-up (Item 84 cost observability)"
    )

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return (
            f"CostSummaryModel(tenant_id={self.tenant_id!r}, "
            f"provider={self.provider!r}, ability={self.ability!r}, "
            f"period={self.period!r}, period_key={self.period_key!r}, "
            f"total_cost_usd={self.total_cost_usd}, call_count={self.call_count})"
        )

    class Create(BaseModel):
        tenant_id: str
        provider: str
        ability: str
        period: PeriodLiteral
        period_key: str
        total_cost_usd: Decimal
        call_count: int = 0

    class Update(BaseModel):
        total_cost_usd: Optional[Decimal] = None
        call_count: Optional[int] = None

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        tenant_id: Optional[StringSearchModel] = None
        provider: Optional[StringSearchModel] = None
        ability: Optional[StringSearchModel] = None
        period: Optional[StringSearchModel] = None
        period_key: Optional[StringSearchModel] = None
        total_cost_usd: Optional[NumericalSearchModel] = None
        call_count: Optional[NumericalSearchModel] = None
        created_at: Optional[DateSearchModel] = None


@dataclass
class _Bucket:
    cost: Decimal = Decimal("0")
    count: int = 0


class CostRollupAggregator:
    """Pure aggregator. Accumulates ``(tenant, provider, ability) -> (cost, count)``
    and emits one ``CostSummaryModel.Create`` per unique key."""

    def __init__(self) -> None:
        self._buckets: Dict[Tuple[str, str, str], _Bucket] = defaultdict(_Bucket)

    def add(
        self,
        *,
        tenant_id: str,
        provider: str,
        ability: str,
        cost: Decimal,
    ) -> None:
        key = (tenant_id, provider, ability)
        bucket = self._buckets[key]
        bucket.cost = bucket.cost + Decimal(str(cost))
        bucket.count = bucket.count + 1

    def is_empty(self) -> bool:
        return not self._buckets

    def into_summaries(
        self,
        *,
        period: str,
        period_key: str,
    ) -> List[CostSummaryModel.Create]:
        summaries: List[CostSummaryModel.Create] = []
        for (tenant_id, provider, ability), bucket in self._buckets.items():
            summaries.append(
                CostSummaryModel.Create(
                    tenant_id=tenant_id,
                    provider=provider,
                    ability=ability,
                    period=period,
                    period_key=period_key,
                    total_cost_usd=bucket.cost,
                    call_count=bucket.count,
                )
            )
        return summaries


READ_ONLY = "Cost summaries are written by the roll-up service only"


class CostSummaryManager(AbstractBLLManager, RouterMixin):
    """Cost summaries over REST and GraphQL, read-only: the roll-up service
    (``BLL_CostSummaryService``) is their only writer.

    ROOT and SYSTEM read every tenant's. Anyone else reads only the tenants
    they answer for: each team they administer (the admin role or one
    extending it, ``TeamAuthority``) and their own account, the tenant of
    the calls they make outside a team. A plain member reads none of their
    team's spend. A summary outside that scope does not exist for them:
    absent from lists, searches and counts, 404 by id.

    Rows are read as ROOT within that scope, never by the generic
    permission filter: the roll-up writes as SYSTEM, whose rows every user
    may read."""

    _model = CostSummaryModel
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.SEARCH,
    ]

    def tenants(self) -> Optional[List[str]]:
        """The tenant ids the requester may read, or None for all of them."""
        from zephyrex.logic.BLL_Auth import UserTeamModel
        from zephyrex.logic.BLL_Auth.team_authority import TeamAuthority

        me = str(self.requester.id)
        if server_side(me):
            return None
        memberships = live_rows(
            UserTeamModel,
            self.model_registry,
            where=lambda db: [db.user_id == me, db.enabled == True],  # noqa: E712
        )
        administered = {
            str(m.team_id)
            for m in memberships
            if TeamAuthority(me, str(m.team_id), self.model_registry).administers()
        }
        return sorted({me, *administered})

    def _scope(self) -> List[Any]:
        """Live rows, of the requester's tenants."""
        db = self.DB
        tenants = self.tenants()
        scope = [db.deleted_at.is_(None)]
        if tenants is not None:
            scope.append(db.tenant_id.in_(tenants))
        return scope

    def _root(self) -> "CostSummaryManager":
        return CostSummaryManager(
            model_registry=self.model_registry, requester_id=env("ROOT_ID")
        )

    def _register_search_transformers(self) -> None:
        self.register_search_transformer("period", self._period_filters)

    def _period_filters(self, value: Any) -> List[Any]:
        """``period`` is a Literal, which the generic search filters skip
        (they read only str, number, bool and date fields): without this a
        ``?period__eq=month`` or a search body's ``period`` matched every
        period. eq, neq and in, as the column holds one of four words."""
        column = self.DB.period
        if not isinstance(value, dict):
            value = {"eq": value}
        conditions: List[Any] = []
        if value.get("eq") is not None:
            conditions.append(column == value["eq"])
        if value.get("neq") is not None:
            conditions.append(column != value["neq"])
        if value.get("in") is not None:
            chosen = value["in"]
            if isinstance(chosen, str):
                chosen = [v.strip() for v in chosen.split(",") if v.strip()]
            conditions.append(column.in_(list(chosen)))
        unknown = sorted(
            k for k, v in value.items() if v is not None and k not in _PERIOD_OPS
        )
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"period filters by eq, neq or in, not {', '.join(unknown)}",
            )
        return conditions

    def list(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["filters"] = [*(kwargs.get("filters") or []), *self._scope()]
        return AbstractBLLManager.list(self._root(), *args, **kwargs)

    def search(self, *args: Any, **kwargs: Any) -> Any:
        kwargs["filters"] = [*(kwargs.get("filters") or []), *self._scope()]
        return AbstractBLLManager.search(self._root(), *args, **kwargs)

    def count(self, **kwargs: Any) -> int:
        kwargs.pop("hook_processed", None)
        simple = {k: v for k, v in kwargs.items() if not isinstance(v, dict)}
        complex_params = {k: v for k, v in kwargs.items() if isinstance(v, dict)}
        filters = self.build_search_filters(complex_params) if complex_params else []
        return int(
            self.DB.count(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                filters=[*filters, *self._scope()],
                **simple,
            )
        )

    def get(
        self,
        include: Optional[Any] = None,
        fields: Optional[Any] = None,
        **kwargs: Any,
    ) -> Any:
        root = self._root()
        entity_id = kwargs.get("id")
        if not entity_id or not AbstractBLLManager.list(
            root, filters=[self.DB.id == entity_id, *self._scope()], limit=1
        ):
            raise HTTPException(status_code=404, detail="Cost summary not found")
        return AbstractBLLManager.get(root, include=include, fields=fields, **kwargs)

    def create(self, **kwargs: Any) -> Any:
        raise HTTPException(status_code=405, detail=READ_ONLY)

    def update(self, id: str, **kwargs: Any) -> Any:
        raise HTTPException(status_code=405, detail=READ_ONLY)

    def batch_update(self, items: List[Dict[str, Any]]) -> List[Any]:
        raise HTTPException(status_code=405, detail=READ_ONLY)

    def delete(self, id: str) -> None:
        raise HTTPException(status_code=405, detail=READ_ONLY)

    def batch_delete(self, ids: List[str]) -> None:
        raise HTTPException(status_code=405, detail=READ_ONLY)


__all__ = [
    "CostSummaryManager",
    "CostSummaryModel",
    "CostRollupAggregator",
    "PeriodLiteral",
]

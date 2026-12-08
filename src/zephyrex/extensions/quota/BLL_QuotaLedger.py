# SPDX-License-Identifier: AGPL-3.0-or-later
"""Quotas kept in the database, consumed atomically across processes.

A ``QuotaModel`` row caps one owner's use of one ability in one period: a
user's (``user_id``), a team's (``team_id``), or a user's within a team
(both). It caps units (``unit_limit``: calls, tokens ...), spend
(``limit_usd_micros``, whole millionths of a dollar so the database adds
them exactly), or both; an unset limit caps nothing.

:func:`consume` takes an amount from every row that applies in one
transaction, each with one conditional UPDATE: it adds the amount only
where the total stays within the limit, and a row it could not take
(``rowcount`` 0) refuses the whole consumption with
:class:`QuotaExhaustedError`, rolled back. Two processes, or two managers
with no memory in common, cannot both take the last of a quota: the
database decides. Nothing is cached and no error is swallowed, so a quota
that cannot be read or written refuses rather than allows (fails closed).

:func:`adjust` trues a consumption up afterwards (an estimate reserved
before a call, the actual cost known after it), never below zero.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any, Callable, ClassVar, List, Optional, Sequence

from pydantic import BaseModel, Field
from sqlalchemy import and_, case, or_, update

from zephyrex.extensions.quota.BLL_Quota import (
    PeriodLiteral,
    QuotaExhaustedError,
    derive_period_key,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractLogicManager import (
    ApplicationModel,
    ModelMeta,
    NumericalSearchModel,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.RootAccess import live_rows

USD_MICROS = Decimal(1_000_000)


def usd_micros(amount: Any) -> int:
    """``amount`` dollars as whole millionths, rounded up: a charge is never
    made smaller than it was."""
    value = Decimal(str(amount))
    if not value.is_finite():
        raise ValueError(f"not an amount: {amount!r}")
    return int((value * USD_MICROS).to_integral_value(rounding=ROUND_CEILING))


class QuotaModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    """One owner's cap on one ability for one period."""

    user_id: Optional[str] = Field(None, description="The user it caps, if any")
    team_id: Optional[str] = Field(None, description="The team it caps, if any")
    ability: str = Field(..., description="The ability it caps, e.g. 'ai_tokens'")
    period: PeriodLiteral = Field(..., description="minute, hour, day, month ...")
    period_key: str = Field(
        ..., description="The period it is for, e.g. '2026-12' for a month"
    )
    unit_limit: Optional[int] = Field(
        None, description="Units allowed in the period; none caps nothing"
    )
    consumed: int = Field(0, description="Units used in the period")
    unit: str = Field("call", description="What a unit is: call, token ...")
    # Millionths of a dollar pass 2**31 at $2,147: stored 64-bit.
    limit_usd_micros: Optional[int] = Field(
        None,
        description="Spend allowed, in millionths of a dollar; none caps nothing",
        json_schema_extra={"big_integer": True},
    )
    consumed_usd_micros: int = Field(
        0,
        description="Spend so far, in millionths of a dollar",
        json_schema_extra={"big_integer": True},
    )

    table_comment: ClassVar[str] = (
        "Per-user / per-team caps on an ability's use and spend in a period"
    )

    class Create(BaseModel):
        user_id: Optional[str] = None
        team_id: Optional[str] = None
        ability: str
        period: PeriodLiteral
        period_key: str
        unit_limit: Optional[int] = Field(None, ge=0)
        unit: str = "call"
        limit_usd_micros: Optional[int] = Field(None, ge=0)

    class Update(BaseModel):
        unit_limit: Optional[int] = Field(None, ge=0)
        limit_usd_micros: Optional[int] = Field(None, ge=0)

    class Search(ApplicationModel.Search, UpdateMixinModel.Search):
        user_id: Optional[StringSearchModel] = None
        team_id: Optional[StringSearchModel] = None
        ability: Optional[StringSearchModel] = None
        period_key: Optional[StringSearchModel] = None
        consumed: Optional[NumericalSearchModel] = None


def quota_scope(row: Any) -> str:
    """Whose quota ``row`` is, for an error: user, team or user-in-team."""
    if row.user_id and row.team_id:
        return f"user:{row.user_id}@team:{row.team_id}"
    if row.team_id:
        return f"team:{row.team_id}"
    return f"user:{row.user_id}"


def quotas_for(
    model_registry: Any,
    user_id: Optional[str],
    team_id: Optional[str],
    ability: str,
    now: Optional[datetime] = None,
) -> List[Any]:
    """The live quotas on ``ability`` that apply now to ``user_id`` acting in
    ``team_id``: the user's own, the team's, and the user's within that team.
    A row for another period (or another owner) does not apply."""

    def where(db: Any) -> List[Any]:
        owners: List[Any] = []
        if user_id:
            owners.append(and_(db.user_id == user_id, db.team_id.is_(None)))
        if team_id:
            owners.append(and_(db.team_id == team_id, db.user_id.is_(None)))
        if user_id and team_id:
            owners.append(and_(db.user_id == user_id, db.team_id == team_id))
        return [db.ability == ability, or_(*owners)]

    if not (user_id or team_id):
        return []
    rows = live_rows(QuotaModel, model_registry, where=where)
    return [
        row
        for row in rows
        if row.period == "billing_cycle"
        or row.period_key == derive_period_key(row.period, now=now)
    ]


def has_allowance(
    model_registry: Any,
    user_id: str,
    extension: str,
    now: Optional[datetime] = None,
) -> bool:
    """Whether ``user_id`` holds any live, current-period quota on
    ``extension``: one whose ability is the extension's name, or starts with
    ``"<extension>:"`` (one of its abilities), owned by the user, by a team
    the user holds a live membership in, or by the user within such a team.
    Item 19: a system-scoped instance serves only a user with an allowance."""
    from zephyrex.database.StaticPermissions import _live_membership_in

    base = model_registry.DB.manager.Base

    def where(db: Any) -> List[Any]:
        member = _live_membership_in(db.team_id, user_id, base)
        return [
            or_(
                db.ability == extension,
                db.ability.startswith(f"{extension}:", autoescape=True),
            ),
            or_(
                and_(db.user_id == user_id, db.team_id.is_(None)),
                and_(db.user_id.is_(None), db.team_id.isnot(None), member),
                and_(db.user_id == user_id, member),
            ),
        ]

    return any(
        row.period == "billing_cycle"
        or row.period_key == derive_period_key(row.period, now=now)
        for row in live_rows(QuotaModel, model_registry, where=where)
    )


def consume(
    model_registry: Any,
    quotas: Sequence[Any],
    amount: int = 0,
    usd: Any = 0,
    scope_of: Callable[[Any], str] = quota_scope,
) -> None:
    """Take ``amount`` units and ``usd`` dollars from every one of
    ``quotas``, all or none. :class:`QuotaExhaustedError` (nothing taken)
    when any of them would go past its limit, or has been deleted; any
    other error propagates, nothing taken."""
    micros = usd_micros(usd)
    if amount < 0 or micros < 0:
        raise ValueError("a consumption is not negative; adjust() gives back")
    if not quotas:
        return
    DB = QuotaModel.DB(model_registry.DB.manager.Base)
    now = datetime.now(timezone.utc)
    session = model_registry.DB.session()
    try:
        for row in quotas:
            taken = session.execute(
                update(DB)
                .where(
                    DB.id == row.id,
                    DB.deleted_at.is_(None),
                    or_(DB.unit_limit.is_(None), DB.consumed + amount <= DB.unit_limit),
                    or_(
                        DB.limit_usd_micros.is_(None),
                        DB.consumed_usd_micros + micros <= DB.limit_usd_micros,
                    ),
                )
                .values(
                    consumed=DB.consumed + amount,
                    consumed_usd_micros=DB.consumed_usd_micros + micros,
                    updated_at=now,
                    updated_by_user_id=env("SYSTEM_ID"),
                )
            )
            if taken.rowcount != 1:
                session.rollback()
                raise QuotaExhaustedError(
                    scope=scope_of(row), ability=row.ability, period=row.period
                )
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def adjust(
    model_registry: Any, quotas: Sequence[Any], amount: int = 0, usd: Any = 0
) -> None:
    """Add ``amount`` units and ``usd`` dollars (either may be negative: a
    refund) to every one of ``quotas``, unconditionally and never below
    zero: the true-up of something already consumed."""
    dollars = Decimal(str(usd))
    micros = usd_micros(dollars) if dollars >= 0 else -usd_micros(-dollars)
    if not quotas or (amount == 0 and micros == 0):
        return
    DB = QuotaModel.DB(model_registry.DB.manager.Base)
    now = datetime.now(timezone.utc)
    session = model_registry.DB.session()
    try:
        session.execute(
            update(DB)
            .where(DB.id.in_([row.id for row in quotas]))
            .values(
                consumed=case(
                    (DB.consumed + amount < 0, 0), else_=DB.consumed + amount
                ),
                consumed_usd_micros=case(
                    (DB.consumed_usd_micros + micros < 0, 0),
                    else_=DB.consumed_usd_micros + micros,
                ),
                updated_at=now,
                updated_by_user_id=env("SYSTEM_ID"),
            )
        )
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


class PersistedUsdQuota:
    """The spend caps on one call: reserve the estimate before it, settle
    the actual cost after it, or release the estimate when it failed.
    ``RotationManager`` uses one per rotation when the quota extension is
    loaded and the caller passed no ``usd_quota`` of its own."""

    def __init__(self, model_registry: Any, quotas: Sequence[Any]) -> None:
        self.model_registry = model_registry
        self.quotas = [q for q in quotas if q.limit_usd_micros is not None]
        self.held = Decimal(0)

    @property
    def limit_usd(self) -> Optional[Decimal]:
        """The tightest spend cap, or None when nothing caps spend."""
        if not self.quotas:
            return None
        return min(Decimal(q.limit_usd_micros) / USD_MICROS for q in self.quotas)

    @property
    def period(self) -> str:
        return self.quotas[0].period if self.quotas else "unknown"

    def reserve(self, estimated: Optional[Decimal]) -> None:
        """Hold ``estimated`` against every cap, or refuse the call."""
        amount = Decimal(str(estimated or 0))
        consume(self.model_registry, self.quotas, usd=amount)
        self.held = amount

    def settle(self, actual: Decimal) -> None:
        """The call cost ``actual``: charge the difference from what was held."""
        held, self.held = self.held, Decimal(0)
        adjust(self.model_registry, self.quotas, usd=Decimal(str(actual)) - held)

    def release(self) -> None:
        """The call failed: give back what was held for it."""
        held, self.held = self.held, Decimal(0)
        if held:
            adjust(self.model_registry, self.quotas, usd=-held)


def persisted_usd_quota(
    model_registry: Any,
    user_id: Optional[str],
    team_id: Optional[str],
    ability: Optional[str],
) -> Optional[PersistedUsdQuota]:
    """The spend caps on ``ability`` for this caller, or None when the quota
    extension is not loaded, the ability is unnamed, or nothing caps spend."""
    if not ability or "quota" not in model_registry.loaded_extension_names():
        return None
    held = PersistedUsdQuota(
        model_registry, quotas_for(model_registry, user_id, team_id, ability)
    )
    return held if held.quotas else None

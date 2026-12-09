# SPDX-License-Identifier: AGPL-3.0-or-later
"""A repeating rota of nights, and swaps both people agree to.

A rota belongs to the account that keeps it (its owner): a cycle of
``cycle_days`` nights from ``starts_on``, each night with one account (a
``RotaNight``). Only the owner sets the nights. Everyone with a night in
the rota, and the owner, can read it and its schedule.

A swap hands one dated night from the person it is with to another member.
It needs both of them: whichever of the two asks, the other answers, and
until they accept the night stays where it was.

Routes: the rota and its nights are the owner's (``/v1/rota``,
``/v1/rota_night``); members use ``/v1/rotas``: ``GET /mine`` (the rotas
they keep or are in), ``GET /{rota_id}/schedule`` (who each night is with,
swaps applied), ``GET``/``POST /{rota_id}/swaps`` and
``POST /swaps/{swap_id}/answer``.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, ClassVar, Dict, List, Literal, Optional, Set, Type

from fastapi import HTTPException
from sqlalchemy import update
from pydantic import BaseModel as ResponseModel
from pydantic import Field

from zephyrex.database.AbstractDatabaseEntity import utc_now
from zephyrex.extensions.privacy.Erasure import register_eraser
from zephyrex.extensions.privacy.Export import register_exporter
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.logic.UserVisibility import require_visible_user
from zephyrex.logic.RootAccess import live_rows, root_delete, root_update
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import each_created
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel

MAX_CYCLE_DAYS = 28
MAX_SCHEDULE_DAYS = 62
PENDING, ACCEPTED, DECLINED = "pending", "accepted", "declined"
SwapStatus = Literal["pending", "accepted", "declined"]


class RotaModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["RotaManager"]]
    name: str = Field(..., description="What the rota is called, e.g. 'Nights'")
    cycle_days: int = Field(..., description="How many nights before it repeats")
    starts_on: date = Field(..., description="The first night of the first cycle")

    table_comment: ClassVar[str] = "Repeating rotas of nights, kept by their owner"

    class Create(BaseModel):
        name: str = Field(..., min_length=1, max_length=100)
        cycle_days: int = Field(..., ge=1, le=MAX_CYCLE_DAYS)
        starts_on: date

    class Update(BaseModel):
        name: Optional[str] = Field(None, min_length=1, max_length=100)
        cycle_days: Optional[int] = Field(None, ge=1, le=MAX_CYCLE_DAYS)
        starts_on: Optional[date] = None

    class Search(ApplicationModel.Search):
        name: Optional[StringSearchModel] = None


class RotaNightModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["RotaNightManager"]]
    rota_id: str = Field(..., description="The rota")
    day_index: int = Field(..., description="Which night of the cycle, from 0")
    user_id: str = Field(..., description="The account that night is with")

    table_comment: ClassVar[str] = "Who each night of a rota's cycle is with"

    class Create(BaseModel):
        rota_id: str
        day_index: int = Field(..., ge=0, lt=MAX_CYCLE_DAYS)
        user_id: str

    class Update(BaseModel):
        user_id: Optional[str] = None

    class Search(ApplicationModel.Search):
        rota_id: Optional[StringSearchModel] = None


class RotaSwapModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["RotaSwapManager"]]
    rota_id: str = Field(..., description="The rota")
    night: date = Field(..., description="The night swapped")
    from_user_id: str = Field(..., description="Whom the night is with before the swap")
    to_user_id: str = Field(..., description="Whom it would be with after")
    status: str = Field(PENDING, description="pending, accepted or declined")

    table_comment: ClassVar[str] = (
        "One-off swaps of a rota's night, agreed by both people"
    )

    class Create(BaseModel):
        rota_id: str
        night: date
        from_user_id: str
        to_user_id: str
        status: str = PENDING

    class Update(BaseModel):
        status: Optional[str] = None

    class Search(ApplicationModel.Search):
        rota_id: Optional[StringSearchModel] = None


class NightEntry(ResponseModel):
    id: str
    day_index: int
    user_id: str
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class RotaEntry(ResponseModel):
    id: str
    name: str
    cycle_days: int
    starts_on: date
    owner_id: str
    nights: List[NightEntry]


class RotaList(ResponseModel):
    rotas: List[RotaEntry]


class ScheduledNight(ResponseModel):
    night: date
    user_id: Optional[str] = Field(
        None, description="Whom it is with; none when the cycle leaves it open"
    )
    swapped: bool = False


class Schedule(ResponseModel):
    rota_id: str
    nights: List[ScheduledNight]


class SwapEntry(ResponseModel):
    id: str
    night: date
    from_user_id: str
    to_user_id: str
    status: str
    requested_by: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SwapList(ResponseModel):
    swaps: List[SwapEntry]


class SwapRequest(ResponseModel):
    night: date
    to_user_id: str


class SwapAnswer(ResponseModel):
    accept: bool


def _rota(rota_id: str, model_registry: Any) -> Any:
    found = live_rows(RotaModel, model_registry, where=lambda db: [db.id == rota_id])
    return found[0] if found else None


def _nights(rota_id: str, model_registry: Any) -> List[Any]:
    return live_rows(
        RotaNightModel, model_registry, where=lambda db: [db.rota_id == rota_id]
    )


def members(rota: Any, nights: List[Any]) -> Set[str]:
    """Who may read a rota: its owner and everyone with a night in it."""
    return {str(rota.created_by_user_id)} | {str(night.user_id) for night in nights}


def _day(value: Any) -> date:
    """A night as a date. The model's own reads give a date; a row read
    straight from the table gives what its column holds: a date from a Date
    column, ISO text from a String one (as the builder mapped ``date`` before
    it mapped it to Date), or midnight's datetime from some drivers."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    day: date = value
    return day


def scheduled(
    starts_on: date,
    cycle_days: int,
    nights: List[Any],
    swaps: List[Any],
    start: date,
    days: int,
) -> List[ScheduledNight]:
    """Who each night from ``start`` is with, for ``days`` nights: the cycle's
    night, then each accepted swap of that night in the order it was
    accepted, from whoever held it then (one from someone who no longer
    held it moves nothing)."""
    by_index = {night.day_index: str(night.user_id) for night in nights}
    accepted: Dict[date, List[tuple[str, str]]] = defaultdict(list)
    for swap in sorted(
        swaps, key=lambda swap: swap.updated_at or swap.created_at or datetime.min
    ):
        if swap.status == ACCEPTED:
            accepted[_day(swap.night)].append(
                (str(swap.from_user_id), str(swap.to_user_id))
            )
    out = []
    for offset in range(days):
        night = start + timedelta(days=offset)
        base = (
            by_index.get((night - starts_on).days % cycle_days)
            if night >= starts_on
            else None
        )
        holder = base
        if base is not None:
            for giver, taker in accepted.get(night, []):
                if giver == holder:
                    holder = taker
        out.append(ScheduledNight(night=night, user_id=holder, swapped=holder != base))
    return out


def _hand_over(model_registry: Any, rota: Any, swap: Any, requester_id: str) -> None:
    """Accept ``swap`` in one transaction, only while its asker still holds
    the night: the night's row of the cycle is claimed first (a row lock on
    Postgres and MySQL, the write lock on SQLite), so a concurrent accept or
    reassignment of that night waits; then the holder is read afresh and the
    status written only if the swap is still pending. 409 otherwise, with
    nothing changed."""
    base = model_registry.DB.manager.Base
    Night, Swap = RotaNightModel.DB(base), RotaSwapModel.DB(base)
    session = model_registry.DB.session()
    try:
        holder = None
        if swap.night >= rota.starts_on:
            day_index = (swap.night - rota.starts_on).days % rota.cycle_days
            claimed = session.execute(
                update(Night)
                .where(
                    Night.rota_id == rota.id,
                    Night.day_index == day_index,
                    Night.deleted_at.is_(None),
                )
                .values(id=Night.id)
            )
            if claimed.rowcount:
                nights = (
                    session.query(Night)
                    .filter(Night.rota_id == rota.id, Night.deleted_at.is_(None))
                    .all()
                )
                # The rota's swaps, not filtered on the night in SQL: a raw
                # read's night may be text or a datetime where the swap holds
                # a date; scheduled() compares them as dates.
                swaps = (
                    session.query(Swap)
                    .filter(Swap.rota_id == rota.id, Swap.deleted_at.is_(None))
                    .all()
                )
                (planned,) = scheduled(
                    rota.starts_on, rota.cycle_days, nights, swaps, swap.night, 1
                )
                holder = planned.user_id
        if holder != str(swap.from_user_id):
            session.rollback()
            raise HTTPException(
                status_code=409, detail="That night is no longer theirs to hand over"
            )
        answered = session.execute(
            update(Swap)
            .where(
                Swap.id == swap.id,
                Swap.status == PENDING,
                Swap.deleted_at.is_(None),
            )
            .values(
                status=ACCEPTED,
                updated_at=utc_now(),
                updated_by_user_id=requester_id,
            )
        )
        if answered.rowcount != 1:
            session.rollback()
            raise HTTPException(status_code=409, detail="That swap has been answered")
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def _swap_entry(swap: Any) -> SwapEntry:
    return SwapEntry(
        id=swap.id,
        night=swap.night,
        from_user_id=swap.from_user_id,
        to_user_id=swap.to_user_id,
        status=swap.status,
        requested_by=swap.created_by_user_id,
        created_at=swap.created_at,
        updated_at=swap.updated_at,
    )


class RotaManager(AbstractBLLManager, RouterMixin):
    """``/v1/rota``: the owner's own rotas."""

    _model = RotaModel


class RotaNightManager(AbstractBLLManager, RouterMixin):
    """``/v1/rota_night``: the nights of the owner's rotas; one per night of the cycle."""

    _model = RotaNightModel

    def create(self, **kwargs: Any) -> Any:
        def owned(fields: Dict[str, Any]) -> Dict[str, Any]:
            rota = _rota(str(fields.get("rota_id")), self.model_registry)
            if rota is None or str(rota.created_by_user_id) != str(self.requester.id):
                raise HTTPException(status_code=404, detail="Rota not found")
            require_visible_user(
                self.model_registry, str(self.requester.id), fields.get("user_id")
            )
            if int(fields.get("day_index", -1)) >= rota.cycle_days:
                raise HTTPException(
                    status_code=422, detail="That night is outside the rota's cycle"
                )
            taken = [
                n
                for n in _nights(rota.id, self.model_registry)
                if n.day_index == fields["day_index"]
            ]
            if taken:
                raise HTTPException(
                    status_code=409,
                    detail="That night already has someone; change it instead",
                )
            return fields

        return super().create(**each_created(kwargs, owned))

    def update(self, id: str, **kwargs: Any) -> Any:
        """A night handed to someone else: only to an account the owner can see."""
        if kwargs.get("user_id") is not None:
            require_visible_user(
                self.model_registry, str(self.requester.id), kwargs["user_id"]
            )
        return super().update(id, **kwargs)


class RotaSwapManager(AbstractBLLManager, RouterMixin):
    """``/v1/rotas``: what members of a rota see and do."""

    _model = RotaSwapModel
    prefix: ClassVar[Optional[str]] = "/v1/rotas"
    tags: ClassVar[Optional[List[str]]] = ["Rota"]
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    def _member_rota(self, rota_id: str) -> tuple[Any, List[Any]]:
        """The rota and its nights, when the requester may read it; else 404."""
        rota = _rota(rota_id, self.model_registry)
        if rota is None:
            raise HTTPException(status_code=404, detail="Rota not found")
        nights = _nights(rota.id, self.model_registry)
        if str(self.requester.id) not in members(rota, nights):
            raise HTTPException(status_code=404, detail="Rota not found")
        return rota, nights

    def _swaps(self, rota_id: str) -> List[Any]:
        return live_rows(
            RotaSwapModel, self.model_registry, where=lambda db: [db.rota_id == rota_id]
        )

    @custom_route(
        method="GET",
        path="/mine",
        output_model=RotaList,
        authentication_type="jwt",
        openapi_tags=("Rota",),
        summary="The rotas you keep, and those you have a night in",
        expose_in=(ExposeIn.REST,),
    )
    def mine_route(self) -> RotaList:
        me = str(self.requester.id)
        mine = {
            night.rota_id
            for night in live_rows(
                RotaNightModel, self.model_registry, where=lambda db: [db.user_id == me]
            )
        }
        rotas = live_rows(
            RotaModel,
            self.model_registry,
            where=lambda db: [(db.created_by_user_id == me) | (db.id.in_(mine))],
        )
        # Every rota's nights in one read, not one per rota.
        shown = [rota.id for rota in rotas]
        nights: Dict[str, List[Any]] = {rota_id: [] for rota_id in shown}
        if shown:
            for night in live_rows(
                RotaNightModel,
                self.model_registry,
                where=lambda db: [db.rota_id.in_(shown)],
            ):
                nights[night.rota_id].append(night)
        return RotaList(
            rotas=[
                RotaEntry(
                    id=rota.id,
                    name=rota.name,
                    cycle_days=rota.cycle_days,
                    starts_on=rota.starts_on,
                    owner_id=str(rota.created_by_user_id),
                    nights=[
                        NightEntry(
                            id=night.id,
                            day_index=night.day_index,
                            user_id=night.user_id,
                            created_at=night.created_at,
                            updated_at=night.updated_at,
                        )
                        for night in sorted(nights[rota.id], key=lambda n: n.day_index)
                    ],
                )
                for rota in sorted(rotas, key=lambda r: r.name)
            ]
        )

    @custom_route(
        method="GET",
        path="/{rota_id}/schedule",
        output_model=Schedule,
        authentication_type="jwt",
        openapi_tags=("Rota",),
        summary="Who each night is with, swaps applied",
        expose_in=(ExposeIn.REST,),
    )
    def schedule_route(
        self, rota_id: str, start: Optional[date] = None, days: int = 14
    ) -> Schedule:
        rota, nights = self._member_rota(rota_id)
        days = max(1, min(days, MAX_SCHEDULE_DAYS))
        first = start or date.today()
        return Schedule(
            rota_id=rota.id,
            nights=scheduled(
                rota.starts_on,
                rota.cycle_days,
                nights,
                self._swaps(rota.id),
                first,
                days,
            ),
        )

    @custom_route(
        method="GET",
        path="/{rota_id}/swaps",
        output_model=SwapList,
        authentication_type="jwt",
        openapi_tags=("Rota",),
        summary="The rota's swaps, asked and answered",
        expose_in=(ExposeIn.REST,),
    )
    def swaps_route(self, rota_id: str) -> SwapList:
        rota, _ = self._member_rota(rota_id)
        swaps = sorted(
            self._swaps(rota.id),
            key=lambda swap: (swap.night, swap.created_at or datetime.min),
        )
        return SwapList(swaps=[_swap_entry(swap) for swap in swaps])

    @custom_route(
        method="POST",
        path="/{rota_id}/swaps",
        input_model=SwapRequest,
        output_model=SwapEntry,
        authentication_type="jwt",
        openapi_tags=("Rota",),
        summary="Ask to hand one night to another member; the other person answers",
        expose_in=(ExposeIn.REST,),
    )
    def ask_route(self, rota_id: str, body: SwapRequest) -> SwapEntry:
        rota, nights = self._member_rota(rota_id)
        me = str(self.requester.id)
        (planned,) = scheduled(
            rota.starts_on, rota.cycle_days, nights, self._swaps(rota.id), body.night, 1
        )
        if planned.user_id is None:
            raise HTTPException(status_code=422, detail="Nobody has that night")
        if (
            body.to_user_id not in members(rota, nights)
            or body.to_user_id == planned.user_id
        ):
            raise HTTPException(
                status_code=422,
                detail="A night is handed to another member of the rota",
            )
        if me not in (planned.user_id, body.to_user_id):
            raise HTTPException(
                status_code=403, detail="Only the two people swapping can ask"
            )
        swap = self.create(
            rota_id=rota.id,
            night=body.night,
            from_user_id=planned.user_id,
            to_user_id=body.to_user_id,
            status=PENDING,
        )
        return _swap_entry(swap)

    @custom_route(
        method="POST",
        path="/swaps/{swap_id}/answer",
        input_model=SwapAnswer,
        output_model=SwapEntry,
        authentication_type="jwt",
        openapi_tags=("Rota",),
        summary="Accept or decline a swap you were asked for",
        expose_in=(ExposeIn.REST,),
    )
    def answer_route(self, swap_id: str, body: SwapAnswer) -> SwapEntry:
        found = live_rows(
            RotaSwapModel, self.model_registry, where=lambda db: [db.id == swap_id]
        )
        if not found:
            raise HTTPException(status_code=404, detail="Swap not found")
        swap = found[0]
        me = str(self.requester.id)
        the_two = {str(swap.from_user_id), str(swap.to_user_id)}
        if me not in the_two:
            raise HTTPException(status_code=404, detail="Swap not found")
        if me == str(swap.created_by_user_id):
            raise HTTPException(
                status_code=403, detail="The other person answers a swap you asked for"
            )
        if swap.status != PENDING:
            raise HTTPException(status_code=409, detail="That swap has been answered")
        if not body.accept:
            return _swap_entry(
                root_update(
                    RotaSwapModel, self.model_registry, swap.id, status=DECLINED
                )
            )
        rota = _rota(str(swap.rota_id), self.model_registry)
        if rota is None:
            raise HTTPException(status_code=404, detail="Swap not found")
        _hand_over(self.model_registry, rota, swap, me)
        (answered,) = live_rows(
            RotaSwapModel, self.model_registry, where=lambda db: [db.id == swap.id]
        )
        return _swap_entry(answered)


RotaModel.Manager = RotaManager
RotaNightModel.Manager = RotaNightManager
RotaSwapModel.Manager = RotaSwapManager


def erase_rota(user_id: str, model_registry: Any) -> None:
    """A deleted account's rotas go, with their nights and swaps; its nights
    in other people's rotas are left open, and its swaps go. Safe to run twice."""
    owned = [
        rota.id
        for rota in live_rows(
            RotaModel,
            model_registry,
            where=lambda db: [db.created_by_user_id == user_id],
        )
    ]
    doomed = [
        (
            RotaNightModel,
            lambda db: [(db.rota_id.in_(owned)) | (db.user_id == user_id)],
        ),
        (
            RotaSwapModel,
            lambda db: [
                (db.rota_id.in_(owned))
                | (db.from_user_id == user_id)
                | (db.to_user_id == user_id)
            ],
        ),
        (RotaModel, lambda db: [db.created_by_user_id == user_id]),
    ]
    for model, conditions in doomed:
        root_delete(model, model_registry, where=conditions)


def export_rota(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """A user's rotas with their nights and swaps, and their nights and
    swaps in other people's."""
    rotas = live_rows(
        RotaModel, model_registry, where=lambda db: [db.created_by_user_id == user_id]
    )
    owned = [r.id for r in rotas]
    return {
        "rotas": rotas,
        "nights": live_rows(
            RotaNightModel,
            model_registry,
            where=lambda db: [(db.rota_id.in_(owned)) | (db.user_id == user_id)],
        ),
        "swaps": live_rows(
            RotaSwapModel,
            model_registry,
            where=lambda db: [
                (db.rota_id.in_(owned))
                | (db.from_user_id == user_id)
                | (db.to_user_id == user_id)
            ],
        ),
    }


register_eraser("rota", erase_rota)
register_exporter("rota", export_rota)


ALL_MODELS: List[type] = [RotaModel, RotaNightModel, RotaSwapModel]

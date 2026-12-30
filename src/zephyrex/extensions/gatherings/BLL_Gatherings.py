# SPDX-License-Identifier: AGPL-3.0-or-later
"""Events a host invites people to, and the guests' answers.

A gathering is its host's: only they change it, invite, take a guest off the
list or call it off. A guest is someone invited; anyone else is answered 404,
as is anyone kept from the gathering by an access denial. A host invites only
accounts they can see (``logic.UserVisibility``, where an app adds its own
rule with ``register_user_visibility``).

**Places.** With a ``capacity``, places go in the order guests said yes; the
host takes none. Who has one is worked out from that order, never stored, so
a place given up goes to the next in line by itself. A guest waiting has a
``waitlist_position``, from 1.

**Another time.** A guest proposes one, the host accepts or declines. When
the time moves, by a proposal or by the host, every answer goes back to
``invited``: a yes to Friday is not a yes to Saturday. Whoever held a place
or a position in line keeps it until they answer again.

**Who sees what.** The host sees everything. A guest sees the gathering, how
many are coming, their own answer and their own proposals; the other guests,
never their notes, only where the host lets guests see each other.

**Calendars** (with the calendar extension). Anyone may put the gathering
into their own calendar; the host also into those of coming guests who let
the host book for them. The events follow when the gathering changes, and go
when it is called off or their guest is no longer coming.

Every action names the gathering as the client read it (If-Match, its
``updated_at``); a stale one is 412 with the gathering as it stands. Routes
are under ``/v1/gatherings``.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Dict, Iterator, List, Literal, Optional, Type

from fastapi import HTTPException
from pydantic import AwareDatetime
from pydantic import BaseModel as ResponseModel
from pydantic import Field, field_validator, model_validator
from sqlalchemy import func, select, update
from starlette.concurrency import run_in_threadpool

from zephyrex.database.AbstractDatabaseEntity import utc_now
from zephyrex.database.StaticPermissions import PermissionType, record_denied, undenied
from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.privacy.Erasure import register_eraser
from zephyrex.extensions.privacy.Export import register_exporter
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.InboundSecurity import within_limit
from zephyrex.lib.Logging import logger
from zephyrex.lib.Preconditions import check_route_row
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.RootAccess import (
    create_as,
    live_row,
    live_rows,
    root_delete,
    root_id,
    root_update,
)
from zephyrex.logic.UserVisibility import require_visible_user
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex

GATHERINGS_PREFIX = "/v1/gatherings"
REFERENCE_TYPE = "gathering"
MAX_TITLE = 200
MAX_DETAILS = 5_000
MAX_NOTE = 1_000
MAX_GUESTS = 100
MAX_CAPACITY = 10_000
MAX_LISTED = 200
MAX_LENGTH = timedelta(days=31)
MAX_PENDING_PROPOSALS = 5
# How often one person's changes may notify another, and how many of their
# changes may notify anyone: a notice carries the host's own words, to someone
# who can't stop them.
HOUR = 3600
MAX_NOTICES_EACH = 10
MAX_NOTIFYING_CHANGES = 60
# How often someone taken off a guest list may be put on it.
MAX_INVITATIONS_EACH = 3
CALENDARS_AT_ONCE = 8
LIVE_ROWS = "deleted_at IS NULL"
# A booking whose event was never recorded (the server stopped midway) may
# be made again after this.
BOOKING_ABANDONED = timedelta(minutes=5)

INVITED, YES, NO, MAYBE = "invited", "yes", "no", "maybe"
PENDING, ACCEPTED, DECLINED = "pending", "accepted", "declined"
Answer = Literal["yes", "no", "maybe"]
NOT_FOUND = "Gathering not found"


class GatheringModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["GatheringManager"]]
    title: str = Field(..., description="What it is called")
    place: Optional[str] = Field(None, description="Where it is")
    details: Optional[str] = Field(
        None, description="Anything else the guests should know"
    )
    starts_at: datetime = Field(..., description="When it starts (UTC)")
    ends_at: datetime = Field(..., description="When it ends (UTC)")
    capacity: Optional[int] = Field(
        None, description="How many guests there is room for; none for any number"
    )
    guests_see_each_other: bool = Field(
        False, description="Whether guests see who else is invited and their answers"
    )
    cancelled_at: Optional[datetime] = Field(
        None, description="When the host called it off"
    )

    table_comment: ClassVar[str] = "Events a host invites people to"

    class Create(BaseModel):
        title: str
        place: Optional[str] = None
        details: Optional[str] = None
        starts_at: datetime
        ends_at: datetime
        capacity: Optional[int] = None
        guests_see_each_other: bool = False

    class Update(BaseModel):
        """Changed only through this module's routes."""

    class Search(ApplicationModel.Search):
        title: Optional[StringSearchModel] = None


class GatheringInvitationModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["GatheringManager"]]
    gathering_id: str = Field(..., description="The gathering")
    user_id: str = Field(..., description="The account invited")
    answer: str = Field(INVITED, description="invited, yes, no or maybe")
    note: Optional[str] = Field(
        None, description="What they told the host with their answer"
    )
    answered_at: Optional[datetime] = Field(None, description="When they last answered")
    place_since: Optional[datetime] = Field(
        None, description="Since when they have held a place in line"
    )

    table_comment: ClassVar[str] = "Who is invited to each gathering, and their answer"
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex("ix_gathering_invitations_gathering_id", ("gathering_id",)),
        TableIndex("ix_gathering_invitations_user_id", ("user_id",)),
        TableIndex(
            "uq_gathering_invitations_live",
            ("gathering_id", "user_id"),
            unique=True,
            where=LIVE_ROWS,
        ),
    )

    class Create(BaseModel):
        gathering_id: str
        user_id: str

    class Update(BaseModel):
        """Changed only through this module's routes."""

    class Search(ApplicationModel.Search):
        gathering_id: Optional[StringSearchModel] = None


class GatheringProposalModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["GatheringManager"]]
    gathering_id: str = Field(..., description="The gathering")
    user_id: str = Field(..., description="The guest who proposed it")
    starts_at: datetime = Field(..., description="When it would start (UTC)")
    ends_at: datetime = Field(..., description="When it would end (UTC)")
    note: Optional[str] = Field(None, description="What they told the host with it")
    status: str = Field(PENDING, description="pending, accepted or declined")

    table_comment: ClassVar[str] = "Other times the guests of a gathering propose"
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex("ix_gathering_proposals_gathering_id", ("gathering_id",)),
        TableIndex("ix_gathering_proposals_user_id", ("user_id",)),
    )

    class Create(BaseModel):
        gathering_id: str
        user_id: str
        starts_at: datetime
        ends_at: datetime
        note: Optional[str] = None

    class Update(BaseModel):
        """Changed only through this module's routes."""

    class Search(ApplicationModel.Search):
        gathering_id: Optional[StringSearchModel] = None


class GatheringBookingModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["GatheringManager"]]
    gathering_id: str = Field(..., description="The gathering")
    user_id: str = Field(..., description="Whose calendar it is in")
    booked_by: str = Field(..., description="Who put it there")
    account_id: str = Field(..., description="Which of their calendar accounts")
    event_id: Optional[str] = Field(
        None, description="The event there; none while being made"
    )

    table_comment: ClassVar[str] = "The calendar events made for each gathering"
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex("ix_gathering_bookings_gathering_id", ("gathering_id",)),
        TableIndex("ix_gathering_bookings_user_id", ("user_id",)),
        TableIndex(
            "uq_gathering_bookings_live",
            ("gathering_id", "user_id"),
            unique=True,
            where=LIVE_ROWS,
        ),
    )

    class Create(BaseModel):
        gathering_id: str
        user_id: str
        booked_by: str
        account_id: str

    class Update(BaseModel):
        """Changed only through this module's routes."""

    class Search(ApplicationModel.Search):
        gathering_id: Optional[StringSearchModel] = None


# -- what clients send and see ------------------------------------------------


SEEING = (
    "Whether guests see who else is invited and their answers, those given "
    "before it was turned on too. Without it they still see how many are "
    "coming, which in a small gathering can tell who"
)


def _checked_times(start: datetime, end: datetime) -> None:
    if end <= start:
        raise ValueError("It must end after it starts")
    if end - start > MAX_LENGTH:
        raise ValueError(f"It lasts at most {MAX_LENGTH.days} days")


def _named(value: Optional[str]) -> Optional[str]:
    if value is not None and not value.strip():
        raise ValueError("It needs a title")
    return value.strip() if value is not None else None


class NewGathering(ResponseModel):
    title: str = Field(..., min_length=1, max_length=MAX_TITLE)
    place: Optional[str] = Field(None, max_length=MAX_TITLE)
    details: Optional[str] = Field(None, max_length=MAX_DETAILS)
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    capacity: Optional[int] = Field(None, ge=1, le=MAX_CAPACITY)
    guests_see_each_other: bool = Field(False, description=SEEING)
    user_ids: List[str] = Field(
        default_factory=list, max_length=MAX_GUESTS, description="Whom to invite"
    )

    _title = field_validator("title")(_named)

    @model_validator(mode="after")
    def _ordered(self) -> "NewGathering":
        _checked_times(self.starts_at, self.ends_at)
        return self


class GatheringChange(ResponseModel):
    """Only the fields sent change; ``null`` clears a place, the details or
    the capacity."""

    title: Optional[str] = Field(None, min_length=1, max_length=MAX_TITLE)
    place: Optional[str] = Field(None, max_length=MAX_TITLE)
    details: Optional[str] = Field(None, max_length=MAX_DETAILS)
    starts_at: Optional[AwareDatetime] = None
    ends_at: Optional[AwareDatetime] = None
    capacity: Optional[int] = Field(None, ge=1, le=MAX_CAPACITY)
    guests_see_each_other: Optional[bool] = Field(None, description=SEEING)

    _title = field_validator("title")(_named)


class NoDetails(ResponseModel):
    """The body of an action that needs nothing more than its path."""


class InviteRequest(ResponseModel):
    user_ids: List[str] = Field(..., min_length=1, max_length=MAX_GUESTS)


class GuestRequest(ResponseModel):
    user_id: str = Field(..., min_length=1)


class AnswerRequest(ResponseModel):
    answer: Answer
    note: Optional[str] = Field(None, max_length=MAX_NOTE)


class ProposalRequest(ResponseModel):
    starts_at: AwareDatetime
    ends_at: AwareDatetime
    note: Optional[str] = Field(None, max_length=MAX_NOTE)

    @model_validator(mode="after")
    def _ordered(self) -> "ProposalRequest":
        _checked_times(self.starts_at, self.ends_at)
        return self


class ProposalAnswer(ResponseModel):
    accept: bool


class BookRequest(ResponseModel):
    include_guests: bool = Field(
        False,
        description="The host only: also the coming guests who let them book",
    )


class GuestEntry(ResponseModel):
    user_id: str
    answer: str = Field(..., description="invited, yes, no or maybe")
    note: Optional[str] = Field(None, description="Shown to the host and its author")
    has_place: bool = Field(
        ..., description="Whether a place is theirs (kept while a new time is asked)"
    )
    waitlist_position: Optional[int] = Field(
        None, description="Their turn in line, from 1; none when not waiting"
    )
    answered_at: Optional[datetime] = None


class ProposalEntry(ResponseModel):
    id: str
    user_id: str
    starts_at: datetime
    ends_at: datetime
    note: Optional[str] = None
    status: str = Field(..., description="pending, accepted or declined")
    created_at: Optional[datetime] = None


class GatheringCounts(ResponseModel):
    invited: int = Field(..., description="Everyone on the list, whatever they said")
    going: int = Field(..., description="Said yes and have a place")
    waiting: int = Field(..., description="In line for a place")
    maybe: int
    no: int
    unanswered: int


class GatheringEntry(ResponseModel):
    id: str
    title: str
    place: Optional[str] = None
    details: Optional[str] = None
    starts_at: datetime
    ends_at: datetime
    capacity: Optional[int] = None
    guests_see_each_other: bool
    cancelled_at: Optional[datetime] = None
    host_id: str
    counts: GatheringCounts
    you: Optional[GuestEntry] = Field(
        None, description="Your own invitation; none for the host"
    )
    guests: List[GuestEntry] = Field(
        default_factory=list,
        description="The host's list; a guest's too where guests see each other",
    )
    proposals: List[ProposalEntry] = Field(
        default_factory=list, description="The host sees all; a guest their own"
    )
    in_your_calendar: bool = Field(
        False, description="Whether it was put into one of your calendars"
    )
    calendars_failed: int = Field(
        0, description="Calendar events this change could not update or remove"
    )
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = Field(
        None, description="Its version: every action names it in If-Match"
    )


class GatheringList(ResponseModel):
    gatherings: List[GatheringEntry]


class Booked(ResponseModel):
    booked: List[str] = Field(..., description="Whose calendars it is now in")
    not_booked: List[str] = Field(
        ..., description="People who don't let the host book, or have no calendar"
    )
    failed: List[str] = Field(..., description="People whose calendar refused it")


# -- the rules ----------------------------------------------------------------


def _stored(moment: datetime) -> datetime:
    """As the columns hold it: UTC, without a zone."""
    return moment.astimezone(UTC).replace(tzinfo=None)


def _shown(moment: Optional[datetime]) -> Optional[datetime]:
    return moment.replace(tzinfo=UTC) if moment is not None else None


def places(guests: List[Any], capacity: Optional[int]) -> Dict[str, int]:
    """Each guest holding a place or waiting for one: 0 with a place, else
    their turn in line, from 1."""
    line = sorted(
        (g for g in guests if g.place_since is not None),
        key=lambda g: (g.place_since, str(g.id)),
    )
    room = len(line) if capacity is None else capacity
    return {str(g.user_id): max(0, n - room) for n, g in enumerate(line, start=1)}


@dataclass
class Held:
    """A gathering with its rows, as one session read them."""

    gathering: Any
    guests: List[Any]
    proposals: List[Any]
    bookings: List[Any]

    @property
    def host_id(self) -> str:
        return str(self.gathering.created_by_user_id)

    def guest(self, user_id: str) -> Optional[Any]:
        return next((g for g in self.guests if str(g.user_id) == user_id), None)

    def with_places(self) -> set[str]:
        line = places(self.guests, self.gathering.capacity)
        return {user for user, turn in line.items() if turn == 0}


def _guest_entry(guest: Any, line: Dict[str, int], with_note: bool) -> GuestEntry:
    turn = line.get(str(guest.user_id))
    return GuestEntry(
        user_id=str(guest.user_id),
        answer=guest.answer,
        note=guest.note if with_note else None,
        has_place=turn == 0,
        waitlist_position=turn or None,
        answered_at=_shown(guest.answered_at),
    )


def entry(held: Held, viewer_id: str) -> GatheringEntry:
    """The gathering as ``viewer_id`` (its host or a guest) may see it."""
    it, line = held.gathering, places(held.guests, held.gathering.capacity)
    hosting = viewer_id == held.host_id
    mine = held.guest(viewer_id)
    said = [g.answer for g in held.guests]
    listed = held.guests if hosting or it.guests_see_each_other else []
    return GatheringEntry(
        id=str(it.id),
        title=it.title,
        place=it.place,
        details=it.details,
        starts_at=it.starts_at.replace(tzinfo=UTC),
        ends_at=it.ends_at.replace(tzinfo=UTC),
        capacity=it.capacity,
        guests_see_each_other=bool(it.guests_see_each_other),
        cancelled_at=_shown(it.cancelled_at),
        host_id=held.host_id,
        counts=GatheringCounts(
            invited=len(said),
            going=sum(
                g.answer == YES and line.get(str(g.user_id)) == 0 for g in held.guests
            ),
            waiting=sum(turn > 0 for turn in line.values()),
            maybe=said.count(MAYBE),
            no=said.count(NO),
            unanswered=said.count(INVITED),
        ),
        you=_guest_entry(mine, line, True) if mine is not None else None,
        guests=[
            _guest_entry(g, line, hosting or str(g.user_id) == viewer_id)
            for g in sorted(listed, key=lambda g: (g.created_at, str(g.id)))
        ],
        proposals=[
            ProposalEntry(
                id=str(p.id),
                user_id=str(p.user_id),
                starts_at=p.starts_at.replace(tzinfo=UTC),
                ends_at=p.ends_at.replace(tzinfo=UTC),
                note=p.note,
                status=p.status,
                created_at=_shown(p.created_at),
            )
            for p in sorted(held.proposals, key=lambda p: (p.created_at, str(p.id)))
            if hosting or str(p.user_id) == viewer_id
        ],
        in_your_calendar=any(
            str(b.user_id) == viewer_id and b.event_id for b in held.bookings
        ),
        # As the row holds them: the version is compared as text.
        created_at=it.created_at,
        updated_at=it.updated_at or it.created_at,
    )


@dataclass
class Notice:
    user_ids: List[str]
    title: str
    content: str


@dataclass
class Change:
    """One change to a gathering, in the session that holds its lock."""

    session: Any
    held: Held
    notices: List[Notice] = field(default_factory=list)
    # Whether it is made, and its guests told, however often they were before.
    unlimited: bool = False

    def tell(self, user_ids: List[str], title: str, content: str) -> None:
        if user_ids:
            self.notices.append(Notice(user_ids, title, content))


def calendar_fields(gathering: Any) -> Dict[str, Any]:
    """The gathering as the calendar extension's event fields. A place or
    details taken away are sent as empty text, which clears them."""
    return {
        "title": gathering.title,
        "start": gathering.starts_at.replace(tzinfo=UTC),
        "end": gathering.ends_at.replace(tzinfo=UTC),
        "location": gathering.place or "",
        "description": gathering.details or "",
    }


class GatheringManager(AbstractBLLManager, RouterMixin):
    """``/v1/gatherings``: events, their guests' answers and proposals."""

    _model = GatheringModel
    prefix: ClassVar[Optional[str]] = GATHERINGS_PREFIX
    tags: ClassVar[Optional[List[str]]] = ["Gatherings"]
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    # -- reading and access ---------------------------------------------------

    @property
    def _me(self) -> str:
        return str(self.requester.id)

    @property
    def _base(self) -> Any:
        return self.model_registry.DB.manager.Base

    def _loaded(self, extension: str) -> bool:
        return extension in self.model_registry.loaded_extension_names()

    def _read(self, session: Any, gatherings: List[Any]) -> List[Held]:
        """``gatherings`` with their rows: one read a table, however many."""
        ids = [g.id for g in gatherings]
        found = {g.id: Held(g, [], [], []) for g in gatherings}
        if ids:
            for model, name in (
                (GatheringInvitationModel, "guests"),
                (GatheringProposalModel, "proposals"),
                (GatheringBookingModel, "bookings"),
            ):
                db = model.DB(self._base)
                for row in session.query(db).filter(
                    db.gathering_id.in_(ids), db.deleted_at.is_(None)
                ):
                    getattr(found[row.gathering_id], name).append(row)
        return list(found.values())

    def _find(self, session: Any, gathering_id: str) -> Held:
        """The gathering, when the requester may see it; else 404."""
        db = GatheringModel.DB(self._base)
        row = (
            session.query(db)
            .filter(db.id == gathering_id, db.deleted_at.is_(None))
            .first()
        )
        if row is None:
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        (held,) = self._read(session, [row])
        if self._me != held.host_id and (
            held.guest(self._me) is None
            or self._denied(session, gathering_id, PermissionType.VIEW)
        ):
            raise HTTPException(status_code=404, detail=NOT_FOUND)
        return held

    def _denied(self, session: Any, gathering_id: str, level: PermissionType) -> bool:
        """Whether an access denial keeps the requester from it at ``level``:
        these reads and writes skip the permission layer, which carries it."""
        return record_denied(
            self._me,
            GatheringModel.DB(self._base),
            gathering_id,
            session,
            self._base,
            level,
        )

    @contextmanager
    def _reading(self) -> Iterator[Any]:
        session = self.model_registry.DB.session()
        try:
            yield session
        finally:
            session.close()

    def _entry(self, gathering_id: str, calendars_failed: int = 0) -> GatheringEntry:
        with self._reading() as session:
            shown = entry(self._find(session, gathering_id), self._me)
        shown.calendars_failed = calendars_failed
        return shown

    # -- changing -------------------------------------------------------------

    @contextmanager
    def _changing(
        self,
        gathering_id: str,
        *,
        host_only: bool = False,
        open_only: bool = True,
        read_version: bool = False,
    ) -> Iterator[Change]:
        """One change, in one transaction that first claims the gathering's
        row (a row lock on Postgres and MySQL, the write lock on SQLite), so
        two at once can't both take the last place or both answer a proposal.
        The request's If-Match is checked under that lock; ``read_version``
        requires one. Whoever gains or loses a place by it is told, once it
        is committed."""
        with self._reading() as looking:
            # Whoever may not see it doesn't get to hold its lock either.
            self._find(looking, gathering_id)
        db = GatheringModel.DB(self._base)
        session = self.model_registry.DB.session()
        try:
            # updated_at is named, or its onupdate would make a new version.
            session.execute(
                update(db)
                .where(db.id == gathering_id, db.deleted_at.is_(None))
                .values(id=db.id, updated_at=db.updated_at)
            )
            held = self._find(session, gathering_id)
            hosting = self._me == held.host_id
            if host_only and not hosting:
                raise HTTPException(status_code=403, detail="Only the host can do that")
            if not hosting and self._denied(session, gathering_id, PermissionType.EDIT):
                raise HTTPException(
                    status_code=403, detail="You can't take part in this gathering"
                )
            check_route_row(
                held.gathering,
                lambda: entry(held, self._me).model_dump(mode="json"),
                required=read_version,
            )
            if open_only and held.gathering.cancelled_at is not None:
                raise HTTPException(status_code=409, detail="It was called off")
            change = Change(session, held)
            before = held.with_places()
            yield change
            self._places_changed(change, before)
            if not change.unlimited:
                self._not_too_often(change)
            session.commit()
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
        for notice in change.notices:
            self._send(gathering_id, notice)

    def _not_too_often(self, change: Change) -> None:
        """429, before anything is saved, for a change that would notify
        someone the requester has notified too often lately."""
        told = {user for notice in change.notices for user in notice.user_ids}
        if not told:
            return
        limits = [(f"gatherings:{self._me}", MAX_NOTIFYING_CHANGES)]
        limits += [
            (f"gatherings:{self._me}:{user}", MAX_NOTICES_EACH) for user in sorted(told)
        ]
        for key, limit in limits:
            if not within_limit(key, limit, HOUR, fail_closed=False):
                raise HTTPException(
                    status_code=429,
                    detail="Your changes have notified people too often: try later",
                    headers={"Retry-After": str(HOUR)},
                )

    def _places_changed(self, change: Change, before: set[str]) -> None:
        held = change.held
        after, title = held.with_places(), held.gathering.title
        told = {str(g.user_id) for g in held.guests if g.answer == YES} - {self._me}
        change.tell(
            sorted((after - before) & told),
            f"A place opened: {title}",
            "You were on the waitlist, and now have a place.",
        )
        change.tell(
            sorted((before - after) & told),
            f"You are on the waitlist: {title}",
            "There is less room than before. You keep your turn in line.",
        )

    def _send(self, gathering_id: str, notice: Notice) -> None:
        """Tell each of them, where the app has notifications. The change is
        made by now, so one that fails is logged and stops nothing."""
        if not self._loaded("auth_notifications"):
            return
        from zephyrex.extensions.auth_notifications.BLL_Auth_Notifications import notify

        for user_id in notice.user_ids:
            try:
                notify(
                    self.model_registry,
                    user_id,
                    notice.title,
                    notice.content,
                    REFERENCE_TYPE,
                    gathering_id,
                )
            except Exception:  # noqa: BLE001 - the change stands without it
                logger.exception(f"gatherings: {user_id} was not notified")

    @staticmethod
    def _not_over(held: Held) -> None:
        if held.gathering.ends_at <= utc_now():
            raise HTTPException(status_code=409, detail="It is over")

    def _invite(self, change: Change, user_ids: List[str]) -> None:
        held = change.held
        new = [
            user
            for user in dict.fromkeys(user_ids)
            if user != held.host_id and held.guest(user) is None
        ]
        if len(held.guests) + len(new) > MAX_GUESTS:
            raise HTTPException(
                status_code=422, detail=f"At most {MAX_GUESTS} guests are invited"
            )
        db = GatheringInvitationModel.DB(self._base)
        often = change.session.execute(
            select(db.user_id)
            .where(db.gathering_id == held.gathering.id, db.user_id.in_(new))
            .group_by(db.user_id)
            .having(func.count() >= MAX_INVITATIONS_EACH)
            .execution_options(include_deleted=True)
        ).first()
        if often:
            raise HTTPException(
                status_code=409,
                detail=f"Someone is invited at most {MAX_INVITATIONS_EACH} times",
            )
        for user_id in new:
            # ROOT's row: neither the host nor the guest holds anything by it.
            row = db(
                id=str(uuid.uuid4()),
                gathering_id=held.gathering.id,
                user_id=user_id,
                answer=INVITED,
                created_at=utc_now(),
                created_by_user_id=root_id(),
            )
            change.session.add(row)
            held.guests.append(row)
        change.tell(
            new,
            f"You are invited: {held.gathering.title}",
            "Say whether you are coming.",
        )

    def _move(self, change: Change, start: datetime, end: datetime) -> None:
        """A new time: everyone is asked again, and keeps their place in line
        until they answer."""
        held = change.held
        held.gathering.starts_at, held.gathering.ends_at = start, end
        for guest in held.guests:
            guest.answer, guest.answered_at = INVITED, None
        change.tell(
            [str(g.user_id) for g in held.guests],
            f"New time: {held.gathering.title}",
            "The time has changed. Say whether you can still come.",
        )

    # -- calendars ------------------------------------------------------------

    def _lets_me_book(self, session: Any, user_ids: List[str]) -> set[str]:
        """Which of them let the requester book into their calendars."""
        from zephyrex.extensions.calendar.BLL_Calendar import AvailabilityShareModel

        db = AvailabilityShareModel.DB(self._base)
        return {
            str(owner)
            for (owner,) in session.execute(
                select(db.created_by_user_id).where(
                    db.viewer_user_id == self._me,
                    db.can_book.is_(True),
                    db.created_by_user_id.in_(user_ids),
                    db.deleted_at.is_(None),
                )
            )
        }

    def _reserve(
        self, gathering_id: str, include_guests: bool
    ) -> tuple[List[str], Booked, Dict[str, Any]]:
        """Bookings to make, one a person, written before any calendar is
        asked: two requests at once don't make two events."""
        from zephyrex.extensions.calendar.BLL_Calendar import CalendarAccountModel

        result = Booked(booked=[], not_booked=[], failed=[])
        reserved: List[str] = []
        with self._changing(gathering_id, host_only=include_guests) as change:
            session, held = change.session, change.held
            self._not_over(held)
            people = [self._me]
            if include_guests:
                seated = held.with_places()
                coming = [
                    str(g.user_id)
                    for g in held.guests
                    if g.answer == YES and str(g.user_id) in seated
                ]
                allowed = self._lets_me_book(session, coming)
                people += [user for user in coming if user in allowed]
                result.not_booked += [user for user in coming if user not in allowed]
            accounts: Dict[str, str] = {}
            db = CalendarAccountModel.DB(self._base)
            for account_id, owner in session.execute(
                select(db.id, db.created_by_user_id)
                .where(db.created_by_user_id.in_(people), db.deleted_at.is_(None))
                .order_by(db.created_at, db.id)
            ):
                accounts.setdefault(str(owner), str(account_id))
            made = GatheringBookingModel.DB(self._base)
            now = utc_now()
            for user_id in people:
                there = [b for b in held.bookings if str(b.user_id) == user_id]
                for old in there:
                    if not old.event_id and old.created_at < now - BOOKING_ABANDONED:
                        old.deleted_at, old.deleted_by_user_id = now, root_id()
                        # Gone before its successor is written.
                        session.flush()
                if any(b.deleted_at is None for b in there):
                    result.booked.append(user_id)
                elif user_id not in accounts:
                    result.not_booked.append(user_id)
                else:
                    booking_id = str(uuid.uuid4())
                    session.add(
                        made(
                            id=booking_id,
                            gathering_id=gathering_id,
                            user_id=user_id,
                            booked_by=self._me,
                            account_id=accounts[user_id],
                            created_at=now,
                            created_by_user_id=root_id(),
                        )
                    )
                    reserved.append(booking_id)
            fields = calendar_fields(held.gathering)
        return reserved, result, fields

    async def _on_calendar(self, account_id: str, method: str, *args: Any) -> Any:
        from zephyrex.extensions.calendar import BLL_Calendar

        account = await run_in_threadpool(
            live_row,
            BLL_Calendar.CalendarAccountModel,
            self.model_registry,
            where=lambda db: [db.id == account_id],
        )
        if account is None:
            raise HTTPException(status_code=404, detail="That calendar is gone")
        return await BLL_Calendar.on_account(
            account, self.model_registry, method, *args
        )

    async def _take_out(self, account_id: str, event_id: str) -> None:
        """Delete an event no booking names (any more)."""
        try:
            await self._on_calendar(account_id, "delete_event", event_id)
        except (BaseExternalError, HTTPException) as err:
            logger.warning("gatherings: a calendar event stays: %s", err)

    async def take_out(self, events: List[tuple[str, str]]) -> None:
        """Delete these events, each an account's id and the event's."""
        for account_id, event_id in events:
            await self._take_out(account_id, event_id)

    async def _follow(self, gathering_id: str) -> int:
        """Bring every calendar event of the gathering in line with it: gone
        where it was called off or its guest is not coming, else as it now
        stands. Answers how many calendars refused."""
        if not self._loaded("calendar"):
            return 0
        wanted, fields = await run_in_threadpool(self._events, gathering_id)
        at_once = asyncio.Semaphore(CALENDARS_AT_ONCE)

        async def bring(booking: Any, keep: bool) -> bool:
            async with at_once:
                try:
                    if keep:
                        await self._on_calendar(
                            booking.account_id, "update_event", booking.event_id, fields
                        )
                        return True
                    await self._on_calendar(
                        booking.account_id, "delete_event", booking.event_id
                    )
                except (BaseExternalError, HTTPException) as err:
                    logger.info("gatherings: a calendar event stays as is: %s", err)
                    return False
            await run_in_threadpool(self._forget, booking.id)
            return True

        done = await asyncio.gather(*(bring(b, keep) for b, keep in wanted))
        return done.count(False)

    def _events(
        self, gathering_id: str
    ) -> tuple[List[tuple[Any, bool]], Dict[str, Any]]:
        """The gathering's calendar events, whether each stays, and what they
        should say. One the host put into a guest's calendar is touched only
        while that guest still lets them."""
        gathering = live_row(
            GatheringModel,
            self.model_registry,
            where=lambda db: [db.id == gathering_id],
        )
        bookings = live_rows(
            GatheringBookingModel,
            self.model_registry,
            where=lambda db: [
                db.gathering_id == gathering_id,
                db.event_id.is_not(None),
            ],
        )
        if gathering is None or not bookings:
            return [], {}
        host = str(gathering.created_by_user_id)
        not_declined = {
            str(g.user_id)
            for g in live_rows(
                GatheringInvitationModel,
                self.model_registry,
                where=lambda db: [db.gathering_id == gathering_id],
            )
            if g.answer != NO
        }
        by_host = [str(b.user_id) for b in bookings if b.booked_by != b.user_id]
        allowed = self._hosts_guests(host, by_host) if by_host else set()
        wanted = []
        for booking in bookings:
            user = str(booking.user_id)
            if booking.booked_by != booking.user_id and user not in allowed:
                continue
            keep = gathering.cancelled_at is None and (
                user == host or user in not_declined
            )
            wanted.append((booking, keep))
        return wanted, calendar_fields(gathering)

    def _hosts_guests(self, host_id: str, user_ids: List[str]) -> set[str]:
        """Which of them let the host book into their calendars now."""
        from zephyrex.extensions.calendar.BLL_Calendar import AvailabilityShareModel

        return {
            str(share.created_by_user_id)
            for share in live_rows(
                AvailabilityShareModel,
                self.model_registry,
                where=lambda db: [
                    db.viewer_user_id == host_id,
                    db.can_book.is_(True),
                    db.created_by_user_id.in_(user_ids),
                ],
            )
        }

    def _forget(self, booking_id: str) -> None:
        root_delete(
            GatheringBookingModel,
            self.model_registry,
            where=lambda db: [db.id == booking_id],
        )

    # -- routes ---------------------------------------------------------------

    @custom_route(
        method="GET",
        path="/mine",
        output_model=GatheringList,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="The gatherings you host or are invited to: to come, or past",
        expose_in=(ExposeIn.REST,),
    )
    def mine_route(self, past: bool = False) -> GatheringList:
        db = GatheringModel.DB(self._base)
        invited = GatheringInvitationModel.DB(self._base)
        now = utc_now()
        with self._reading() as session:
            to_me: Any = db.id.in_(
                select(invited.gathering_id).where(
                    invited.user_id == self._me, invited.deleted_at.is_(None)
                )
            )
            for kept in undenied(
                self._me, db, session, self._base, PermissionType.VIEW
            ):
                to_me = to_me & kept
            rows = (
                session.query(db)
                .filter(
                    db.deleted_at.is_(None),
                    db.ends_at <= now if past else db.ends_at > now,
                    (db.created_by_user_id == self._me) | to_me,
                )
                .order_by(db.starts_at.desc() if past else db.starts_at, db.id)
                .limit(MAX_LISTED)
                .all()
            )
            return GatheringList(
                gatherings=[entry(held, self._me) for held in self._read(session, rows)]
            )

    @custom_route(
        method="POST",
        path="",
        input_model=NewGathering,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Host a gathering, and invite people to it",
        expose_in=(ExposeIn.REST,),
    )
    def host_route(self, body: NewGathering) -> GatheringEntry:
        self._require_future(body.ends_at)
        guests = [user for user in dict.fromkeys(body.user_ids) if user != self._me]
        for user_id in guests:
            require_visible_user(self.model_registry, self._me, user_id)
        made = create_as(
            GatheringModel,
            self.model_registry,
            self._me,
            title=body.title,
            place=body.place,
            details=body.details,
            starts_at=_stored(body.starts_at),
            ends_at=_stored(body.ends_at),
            capacity=body.capacity,
            guests_see_each_other=body.guests_see_each_other,
        )
        if guests:
            try:
                with self._changing(str(made.id)) as change:
                    self._invite(change, guests)
            except HTTPException:
                root_delete(
                    GatheringModel,
                    self.model_registry,
                    where=lambda db: [db.id == str(made.id)],
                )
                raise
        return self._entry(str(made.id))

    @staticmethod
    def _require_future(end: datetime) -> None:
        if _stored(end) <= utc_now():
            raise HTTPException(status_code=422, detail="That time is past")

    @custom_route(
        method="GET",
        path="/{gathering_id}",
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="A gathering you host or are invited to",
        expose_in=(ExposeIn.REST,),
    )
    def read_route(self, gathering_id: str) -> GatheringEntry:
        return self._entry(gathering_id)

    @custom_route(
        method="POST",
        path="/{gathering_id}/details",
        input_model=GatheringChange,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Change your gathering; a new time asks every guest again",
        expose_in=(ExposeIn.REST,),
    )
    async def change_route(
        self, gathering_id: str, body: GatheringChange
    ) -> GatheringEntry:
        await run_in_threadpool(self._change, gathering_id, body)
        failed = await self._follow(gathering_id)
        return await run_in_threadpool(self._entry, gathering_id, failed)

    def _change(self, gathering_id: str, body: GatheringChange) -> None:
        sent = body.model_fields_set
        with self._changing(gathering_id, host_only=True) as change:
            it = change.held.gathering
            for name in ("title", "guests_see_each_other"):
                if getattr(body, name) is not None:
                    setattr(it, name, getattr(body, name))
            for name in ("place", "details", "capacity"):
                if name in sent:
                    setattr(it, name, getattr(body, name))
            start = _stored(body.starts_at) if body.starts_at else it.starts_at
            end = _stored(body.ends_at) if body.ends_at else it.ends_at
            if (start, end) != (it.starts_at, it.ends_at):
                try:
                    _checked_times(start, end)
                except ValueError as err:
                    raise HTTPException(status_code=422, detail=str(err)) from err
                self._require_future(end.replace(tzinfo=UTC))
                self._move(change, start, end)

    @custom_route(
        method="POST",
        path="/{gathering_id}/cancel",
        input_model=NoDetails,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Call off your gathering; its guests are told and still see it",
        expose_in=(ExposeIn.REST,),
    )
    async def cancel_route(self, gathering_id: str, body: NoDetails) -> GatheringEntry:
        """Asked again, it only takes out calendar events that stayed."""
        await run_in_threadpool(self._cancel, gathering_id)
        failed = await self._follow(gathering_id)
        return await run_in_threadpool(self._entry, gathering_id, failed)

    def _cancel(self, gathering_id: str) -> None:
        with self._changing(gathering_id, host_only=True, open_only=False) as change:
            if change.held.gathering.cancelled_at is not None:
                return
            change.unlimited = True
            change.held.gathering.cancelled_at = utc_now()
            change.tell(
                [str(g.user_id) for g in change.held.guests if g.answer != NO],
                f"Called off: {change.held.gathering.title}",
                "The host has called it off.",
            )

    @custom_route(
        method="POST",
        path="/{gathering_id}/invite",
        input_model=InviteRequest,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Invite more people; those already invited are left as they are",
        expose_in=(ExposeIn.REST,),
    )
    def invite_route(self, gathering_id: str, body: InviteRequest) -> GatheringEntry:
        with self._changing(gathering_id, host_only=True) as change:
            self._not_over(change.held)
            for user_id in dict.fromkeys(body.user_ids):
                require_visible_user(self.model_registry, self._me, user_id)
            self._invite(change, body.user_ids)
        return self._entry(gathering_id)

    @custom_route(
        method="POST",
        path="/{gathering_id}/uninvite",
        input_model=GuestRequest,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Take someone off your guest list",
        expose_in=(ExposeIn.REST,),
    )
    async def uninvite_route(
        self, gathering_id: str, body: GuestRequest
    ) -> GatheringEntry:
        await run_in_threadpool(self._uninvite, gathering_id, body.user_id)
        failed = await self._follow(gathering_id)
        return await run_in_threadpool(self._entry, gathering_id, failed)

    def _uninvite(self, gathering_id: str, user_id: str) -> None:
        with self._changing(gathering_id, host_only=True) as change:
            held, now = change.held, utc_now()
            guest = held.guest(user_id)
            if guest is None:
                raise HTTPException(status_code=404, detail="They are not invited")
            theirs = [p for p in held.proposals if str(p.user_id) == user_id]
            for row in (guest, *theirs):
                row.deleted_at, row.deleted_by_user_id = now, self._me
            held.guests.remove(guest)
            change.tell(
                [user_id],
                f"No longer invited: {held.gathering.title}",
                "The host has taken you off the guest list.",
            )

    @custom_route(
        method="POST",
        path="/{gathering_id}/answer",
        input_model=AnswerRequest,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Say whether you are coming to the gathering as you read it",
        expose_in=(ExposeIn.REST,),
    )
    async def answer_route(
        self, gathering_id: str, body: AnswerRequest
    ) -> GatheringEntry:
        await run_in_threadpool(self._answer, gathering_id, body)
        failed = await self._follow(gathering_id) if body.answer == NO else 0
        return await run_in_threadpool(self._entry, gathering_id, failed)

    def _answer(self, gathering_id: str, body: AnswerRequest) -> None:
        with self._changing(gathering_id, read_version=True) as change:
            self._not_over(change.held)
            guest = change.held.guest(self._me)
            if guest is None:
                raise HTTPException(status_code=409, detail="You are the host")
            # Nobody is kept from saying no. It can't be used to pester: a place
            # given up is taken again only at the end of the line.
            change.unlimited = True
            now = utc_now()
            guest.answer, guest.note = body.answer, body.note
            guest.answered_at = now
            guest.place_since = (
                (guest.place_since or now) if body.answer == YES else None
            )

    @custom_route(
        method="POST",
        path="/{gathering_id}/proposals",
        input_model=ProposalRequest,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Propose another time to the host",
        expose_in=(ExposeIn.REST,),
    )
    def propose_route(self, gathering_id: str, body: ProposalRequest) -> GatheringEntry:
        self._require_future(body.ends_at)
        with self._changing(gathering_id) as change:
            held = change.held
            self._not_over(held)
            if held.guest(self._me) is None:
                raise HTTPException(
                    status_code=409, detail="You are the host: change the time instead"
                )
            waiting = [
                p
                for p in held.proposals
                if str(p.user_id) == self._me and p.status == PENDING
            ]
            if len(waiting) >= MAX_PENDING_PROPOSALS:
                raise HTTPException(
                    status_code=409,
                    detail=f"The host has {MAX_PENDING_PROPOSALS} of yours to answer",
                )
            change.session.add(
                GatheringProposalModel.DB(self._base)(
                    id=str(uuid.uuid4()),
                    gathering_id=gathering_id,
                    user_id=self._me,
                    starts_at=_stored(body.starts_at),
                    ends_at=_stored(body.ends_at),
                    note=body.note,
                    status=PENDING,
                    created_at=utc_now(),
                    created_by_user_id=root_id(),
                )
            )
            change.tell(
                [held.host_id],
                f"Another time proposed: {held.gathering.title}",
                "A guest proposes another time. Accept it or decline it.",
            )
        return self._entry(gathering_id)

    @custom_route(
        method="POST",
        path="/{gathering_id}/proposals/{proposal_id}/answer",
        input_model=ProposalAnswer,
        output_model=GatheringEntry,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Accept a guest's time, which moves the gathering, or decline it",
        expose_in=(ExposeIn.REST,),
    )
    async def decide_route(
        self, gathering_id: str, proposal_id: str, body: ProposalAnswer
    ) -> GatheringEntry:
        await run_in_threadpool(self._decide, gathering_id, proposal_id, body.accept)
        failed = await self._follow(gathering_id) if body.accept else 0
        return await run_in_threadpool(self._entry, gathering_id, failed)

    def _decide(self, gathering_id: str, proposal_id: str, accept: bool) -> None:
        with self._changing(gathering_id, host_only=True) as change:
            held = change.held
            found = next((p for p in held.proposals if str(p.id) == proposal_id), None)
            if found is None:
                raise HTTPException(status_code=404, detail="Proposal not found")
            if found.status != PENDING:
                raise HTTPException(status_code=409, detail="It has been answered")
            if accept:
                self._require_future(found.ends_at.replace(tzinfo=UTC))
                found.status = ACCEPTED
                self._move(change, found.starts_at, found.ends_at)
            else:
                found.status = DECLINED
                change.tell(
                    [str(found.user_id)],
                    f"The time stays: {held.gathering.title}",
                    "The host declined the time you proposed.",
                )

    @custom_route(
        method="POST",
        path="/{gathering_id}/book",
        input_model=BookRequest,
        output_model=Booked,
        authentication_type="jwt",
        openapi_tags=("Gatherings",),
        summary="Put it into your calendar, and (its host) into those of coming guests",
        expose_in=(ExposeIn.REST,),
    )
    async def book_route(self, gathering_id: str, body: BookRequest) -> Booked:
        if not self._loaded("calendar"):
            raise HTTPException(status_code=409, detail="This app has no calendars")
        reserved, result, fields = await run_in_threadpool(
            self._reserve, gathering_id, body.include_guests
        )
        at_once = asyncio.Semaphore(CALENDARS_AT_ONCE)

        async def book(booking_id: str) -> None:
            booking = await run_in_threadpool(
                live_row,
                GatheringBookingModel,
                self.model_registry,
                where=lambda db: [db.id == booking_id],
            )
            if booking is None:
                return
            user = str(booking.user_id)
            if user != self._me and not await run_in_threadpool(
                self._hosts_guests, self._me, [user]
            ):
                await run_in_threadpool(self._forget, booking_id)
                result.not_booked.append(user)
                return
            async with at_once:
                try:
                    event = await self._on_calendar(
                        booking.account_id, "create_event", fields
                    )
                except (BaseExternalError, HTTPException) as err:
                    logger.info("gatherings: %s's calendar refused it: %s", user, err)
                    await run_in_threadpool(self._forget, booking_id)
                    result.failed.append(user)
                    return
            try:
                await run_in_threadpool(
                    root_update,
                    GatheringBookingModel,
                    self.model_registry,
                    booking_id,
                    event_id=str(event["id"]),
                )
            except HTTPException:
                # So slow that the booking was given up: nothing would follow
                # this event, so it goes again.
                await self._take_out(booking.account_id, str(event["id"]))
                result.failed.append(user)
                return
            result.booked.append(user)

        await asyncio.gather(*(book(booking_id) for booking_id in reserved))
        # Changed, called off or declined while the calendars were asked: the
        # new events follow too.
        if reserved:
            events, now = await run_in_threadpool(self._events, gathering_id)
            gone = {str(booking.user_id) for booking, keep in events if not keep}
            if gone or (now and now != fields):
                await self._follow(gathering_id)
            result.not_booked += [user for user in result.booked if user in gone]
            result.booked = [user for user in result.booked if user not in gone]
        return result


GatheringModel.Manager = GatheringManager
GatheringInvitationModel.Manager = GatheringManager
GatheringProposalModel.Manager = GatheringManager
GatheringBookingModel.Manager = GatheringManager


# -- a user's data --------------------------------------------------------------

_THEIRS = (
    ("invitations", GatheringInvitationModel),
    ("proposals", GatheringProposalModel),
    ("bookings", GatheringBookingModel),
)


def _events_of_the_erased(
    user_id: str, hosted: List[str], model_registry: Any
) -> List[tuple[str, str]]:
    """The events of ``hosted`` in guests' calendars: their own, and those the
    host put there while they still let them. The erased account's calendar is
    its own, and stays as it is."""
    manager = GatheringManager.as_root(model_registry)
    if not hosted or not manager._loaded("calendar"):
        return []
    bookings = live_rows(
        GatheringBookingModel,
        model_registry,
        where=lambda db: [
            db.gathering_id.in_(hosted),
            db.user_id != user_id,
            db.event_id.is_not(None),
        ],
    )
    by_host = [str(b.user_id) for b in bookings if b.booked_by != b.user_id]
    allowed = manager._hosts_guests(user_id, by_host) if by_host else set()
    return [
        (str(b.account_id), str(b.event_id))
        for b in bookings
        if b.booked_by == b.user_id or str(b.user_id) in allowed
    ]


def erase_gatherings(user_id: str, model_registry: Any) -> None:
    """A deleted account's gatherings go, with everything in them and their
    events in guests' calendars, and so do its invitations, proposals and
    bookings in other people's. Safe to run twice."""
    hosted = [
        str(g.id)
        for g in live_rows(
            GatheringModel,
            model_registry,
            where=lambda db: [db.created_by_user_id == user_id],
        )
    ]
    events = _events_of_the_erased(user_id, hosted, model_registry)
    for _, model in _THEIRS:
        root_delete(
            model,
            model_registry,
            where=lambda db: [(db.gathering_id.in_(hosted)) | (db.user_id == user_id)],
        )
    root_delete(
        GatheringModel,
        model_registry,
        where=lambda db: [db.created_by_user_id == user_id],
    )
    if events:
        from zephyrex.logic.BackgroundWork import fire_and_forget

        # A deletion doesn't wait for other people's calendars.
        fire_and_forget(
            GatheringManager.as_root(model_registry).take_out(events),
            owner=model_registry.database_manager,
        )


def export_gatherings(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """The gatherings a user hosts, and their own invitations, proposals and
    bookings anywhere (never what other guests told a host)."""
    return {
        "gatherings": live_rows(
            GatheringModel,
            model_registry,
            where=lambda db: [db.created_by_user_id == user_id],
        ),
        **{
            name: live_rows(
                model, model_registry, where=lambda db: [db.user_id == user_id]
            )
            for name, model in _THEIRS
        },
    }


register_eraser("gatherings", erase_gatherings)
register_exporter("gatherings", export_gatherings)


ALL_MODELS: List[type] = [
    GatheringModel,
    GatheringInvitationModel,
    GatheringProposalModel,
    GatheringBookingModel,
]

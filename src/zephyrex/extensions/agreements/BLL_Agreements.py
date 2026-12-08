# SPDX-License-Identifier: AGPL-3.0-or-later
"""Written agreements between people, confirmed by each and revisited together.

An agreement is started by one account (its owner), who names the other
accounts in it (its parties; the owner is one too). Every party reads it and
writes it: its title, when to revisit it, and its terms. A term is one thing
agreed; its kind is one the app names with ``register_term_kinds`` (a house
agreement's clauses, a couple's likes and limits), ``"term"`` by default.

Each party confirms the agreement as it stands. Any change to its terms
moves it to a new version, and everyone confirms again; until they all
have, it is not in effect. A party may leave; only the owner adds people,
and deletes it.

Routes, all under ``/v1/agreements``: ``GET /mine``; ``POST ""`` (start
one); ``POST /{id}/details``; ``POST /{id}/remove``; ``POST /{id}/parties`` and
``POST /{id}/parties/remove``; ``POST /{id}/terms``, ``POST
/terms/{term_id}`` and ``POST /terms/{term_id}/remove``; ``POST
/{id}/confirm``.
"""

from collections import defaultdict
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, ClassVar, Dict, List, Optional, Type

from fastapi import HTTPException
from pydantic import BaseModel as ResponseModel
from pydantic import Field

from zephyrex.extensions.privacy.Erasure import register_eraser
from zephyrex.extensions.privacy.Export import register_exporter
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Logging import logger
from zephyrex.lib.Preconditions import check_route_row, route_if_match_sent
from zephyrex.logic.UserVisibility import require_visible_user
from zephyrex.database.AbstractDatabaseEntity import audit_reads
from zephyrex.logic.RootAccess import (
    create_as,
    db_for,
    live_rows,
    root_delete,
    root_id,
    root_update,
)
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel

DEFAULT_TERM_KINDS: tuple[str, ...] = ("term",)
_term_kinds: tuple[str, ...] = DEFAULT_TERM_KINDS


def register_term_kinds(kinds: Sequence[str]) -> None:
    """The kinds of term this app's agreements hold; the first is the default."""
    global _term_kinds
    named = tuple(dict.fromkeys(k.strip() for k in kinds if k.strip()))
    if not named:
        raise ValueError("register_term_kinds needs at least one kind")
    _term_kinds = named


def term_kinds() -> tuple[str, ...]:
    """The kinds registered, the default first."""
    return _term_kinds


def _kind(kind: str | None) -> str:
    if kind is None:
        return _term_kinds[0]
    if kind not in _term_kinds:
        raise HTTPException(
            status_code=422,
            detail=f"A term's kind is one of: {', '.join(_term_kinds)}",
        )
    return kind


MAX_PARTIES = 12
MAX_TERMS = 200
MAX_TITLE = 200
MAX_TERM = 2000


class AgreementModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["AgreementManager"]]
    title: str = Field(..., description="What the agreement is called")
    revisit_on: Optional[date] = Field(None, description="When to look at it again")
    version: int = Field(1, description="Moves on whenever its terms change")

    table_comment: ClassVar[str] = "Written agreements between people"

    class Create(BaseModel):
        title: str = Field(..., min_length=1, max_length=MAX_TITLE)
        revisit_on: Optional[date] = None
        version: int = 1

    class Update(BaseModel):
        title: Optional[str] = Field(None, min_length=1, max_length=MAX_TITLE)
        revisit_on: Optional[date] = None
        version: Optional[int] = None

    class Search(ApplicationModel.Search):
        title: Optional[StringSearchModel] = None


class AgreementPartyModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["AgreementPartyManager"]]
    agreement_id: str = Field(..., description="The agreement")
    user_id: str = Field(..., description="The account that is party to it")
    confirmed_version: Optional[int] = Field(
        None, description="The version they last confirmed; none until they do"
    )

    table_comment: ClassVar[str] = (
        "Who is party to each agreement, and what they confirmed"
    )

    class Create(BaseModel):
        agreement_id: str
        user_id: str
        confirmed_version: Optional[int] = None

    class Update(BaseModel):
        confirmed_version: Optional[int] = None

    class Search(ApplicationModel.Search):
        agreement_id: Optional[StringSearchModel] = None


class AgreementTermModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["AgreementTermManager"]]
    agreement_id: str = Field(..., description="The agreement")
    kind: str = Field("term", description="What kind of term; the app names the kinds")
    text: str = Field(..., description="The term, in the parties' own words")
    position: int = Field(0, description="Its place in the agreement")
    written_by: str = Field(..., description="The party who last wrote it")

    table_comment: ClassVar[str] = (
        "The terms of each agreement: things agreed, likes and limits"
    )

    class Create(BaseModel):
        agreement_id: str
        kind: str = "term"
        text: str
        position: int = 0
        written_by: str

    class Update(BaseModel):
        kind: Optional[str] = None
        text: Optional[str] = None
        position: Optional[int] = None
        written_by: Optional[str] = None

    class Search(ApplicationModel.Search):
        agreement_id: Optional[StringSearchModel] = None


class TermEntry(ResponseModel):
    id: str
    kind: str
    text: str
    position: int
    written_by: str
    updated_at: Optional[datetime] = None


class PartyEntry(ResponseModel):
    user_id: str
    confirmed: bool = Field(..., description="Whether they confirmed this version")
    confirmed_version: Optional[int] = None


class AgreementEntry(ResponseModel):
    id: str
    title: str
    revisit_on: Optional[date] = None
    version: int
    owner_id: str
    parties: List[PartyEntry]
    terms: List[TermEntry]
    in_effect: bool = Field(..., description="Every party has confirmed this version")
    updated_at: Optional[datetime] = None


class AgreementList(ResponseModel):
    agreements: List[AgreementEntry]


class AgreementStart(ResponseModel):
    title: str = Field(..., min_length=1, max_length=MAX_TITLE)
    revisit_on: Optional[date] = None
    party_user_ids: List[str] = Field(default_factory=list, max_length=MAX_PARTIES)


class AgreementChange(ResponseModel):
    title: Optional[str] = Field(None, min_length=1, max_length=MAX_TITLE)
    revisit_on: Optional[date] = None
    clear_revisit: bool = Field(False, description="Stop asking to revisit it")


class NoDetails(ResponseModel):
    """The body of an action that needs nothing more than its path."""


class PartyRequest(ResponseModel):
    user_id: str


class TermRequest(ResponseModel):
    kind: Optional[str] = Field(
        None, max_length=40, description="Its kind; the default when left out"
    )
    text: str = Field(..., min_length=1, max_length=MAX_TERM)


class TermChange(ResponseModel):
    kind: Optional[str] = Field(None, max_length=40)
    text: Optional[str] = Field(None, min_length=1, max_length=MAX_TERM)


def in_effect(version: int, parties: List[Any]) -> bool:
    """Whether every party has confirmed ``version``."""
    return bool(parties) and all(p.confirmed_version == version for p in parties)


def _entry(agreement: Any, parties: List[Any], terms: List[Any]) -> AgreementEntry:
    return AgreementEntry(
        id=agreement.id,
        title=agreement.title,
        revisit_on=agreement.revisit_on,
        version=agreement.version,
        owner_id=str(agreement.created_by_user_id),
        parties=[
            PartyEntry(
                user_id=str(p.user_id),
                confirmed=p.confirmed_version == agreement.version,
                confirmed_version=p.confirmed_version,
            )
            for p in sorted(parties, key=lambda p: p.created_at or datetime.min)
        ],
        terms=[
            TermEntry(
                id=t.id,
                kind=t.kind,
                text=t.text,
                position=t.position,
                written_by=str(t.written_by),
                updated_at=t.updated_at or t.created_at,
            )
            for t in sorted(
                terms, key=lambda t: (t.position, t.created_at or datetime.min)
            )
        ],
        in_effect=in_effect(agreement.version, parties),
        updated_at=agreement.updated_at or agreement.created_at,
    )


class AgreementPartyManager(AbstractBLLManager, RouterMixin):
    """Parties are kept through ``/v1/agreements``; no routes of their own."""

    _model = AgreementPartyModel
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []


class AgreementTermManager(AbstractBLLManager, RouterMixin):
    """Terms are kept through ``/v1/agreements``; no routes of their own."""

    _model = AgreementTermModel
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []


# TODO(set 23): a confirmation without If-Match is refused (428) from set 23.
# Set 22's deployed clients send none, and apps upgrade client and server
# separately: for set 22 one is accepted with a deprecation warning, and one
# that is sent is always checked.
CONFIRM_REQUIRES_IF_MATCH = False
_warned_unnamed_confirm = False


def _warn_unnamed_confirm() -> None:
    """Once per process: a client confirmed without naming the version."""
    global _warned_unnamed_confirm
    if _warned_unnamed_confirm:
        return
    _warned_unnamed_confirm = True
    logger.warning(
        "DEPRECATED: an agreement was confirmed without If-Match; from set 23 "
        "a confirmation must name the version read (428 without one)"
    )


class AgreementManager(AbstractBLLManager, RouterMixin):
    """``/v1/agreements``: what the parties to an agreement see and do."""

    _model = AgreementModel
    prefix: ClassVar[Optional[str]] = "/v1/agreements"
    tags: ClassVar[Optional[List[str]]] = ["Agreements"]
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    @property
    def _me(self) -> str:
        return str(self.requester.id)

    def _parties(self, agreement_id: str) -> List[Any]:
        return live_rows(
            AgreementPartyModel,
            self.model_registry,
            where=lambda db: [db.agreement_id == agreement_id],
        )

    def _terms(self, agreement_id: str) -> List[Any]:
        return live_rows(
            AgreementTermModel,
            self.model_registry,
            where=lambda db: [db.agreement_id == agreement_id],
        )

    def _party_to(self, agreement_id: str) -> tuple[Any, List[Any]]:
        """The agreement and its parties, when the requester is one; else 404."""
        found = live_rows(
            AgreementModel,
            self.model_registry,
            where=lambda db: [db.id == agreement_id],
        )
        parties = self._parties(agreement_id) if found else []
        if not found or self._me not in {str(p.user_id) for p in parties}:
            raise HTTPException(status_code=404, detail="Agreement not found")
        return found[0], parties

    def _owned(self, agreement_id: str) -> tuple[Any, List[Any]]:
        agreement, parties = self._party_to(agreement_id)
        if str(agreement.created_by_user_id) != self._me:
            raise HTTPException(
                status_code=403, detail="Only the person who started it can do that"
            )
        return agreement, parties

    def _held(self, agreement: Any, *, required: bool = False) -> None:
        """Every action on an agreement names it as the client read it: the
        If-Match is the agreement's version, checked before anything is
        written, so a stale one is 412 with the agreement as it now stands
        (a party confirms only terms they have seen; a term changed or
        removed, or a party taken out, from a stale view writes nothing)."""
        check_route_row(
            agreement,
            lambda: self._shown(agreement.id).model_dump(mode="json"),
            required=required,
        )

    def _erased_by_me(self, agreement_id: str) -> bool:
        """Whether the requester started an agreement that is deleted: an
        erase stopped part way leaves its terms and parties to finish."""
        db = db_for(AgreementModel, self.model_registry)
        with audit_reads():
            found = db.list(
                requester_id=root_id(),
                model_registry=self.model_registry,
                filters=[db.id == agreement_id, db.deleted_at.isnot(None)],
                return_type="dto",
                override_dto=AgreementModel,
            )
        return any(str(a.created_by_user_id) == self._me for a in found or [])

    def _shown(self, agreement_id: str) -> AgreementEntry:
        agreement, parties = self._party_to(agreement_id)
        return _entry(agreement, parties, self._terms(agreement_id))

    def _changed(self, agreement: Any) -> AgreementEntry:
        """Terms changed: a new version, which everyone confirms again."""
        root_update(
            AgreementModel,
            self.model_registry,
            agreement.id,
            version=agreement.version + 1,
        )
        return self._shown(agreement.id)

    def _term(self, term_id: str) -> tuple[Any, Any]:
        found = live_rows(
            AgreementTermModel, self.model_registry, where=lambda db: [db.id == term_id]
        )
        if not found:
            raise HTTPException(status_code=404, detail="Term not found")
        agreement, _ = self._party_to(found[0].agreement_id)
        return agreement, found[0]

    def _mine(self) -> AgreementList:
        me = self._me
        ids = {
            p.agreement_id
            for p in live_rows(
                AgreementPartyModel,
                self.model_registry,
                where=lambda db: [db.user_id == me],
            )
        }
        found = (
            live_rows(
                AgreementModel, self.model_registry, where=lambda db: [db.id.in_(ids)]
            )
            if ids
            else []
        )
        # Every agreement's parties and terms in one read each, not one per
        # agreement.
        shown = [a.id for a in found]
        parties: Dict[str, List[Any]] = defaultdict(list)
        terms: Dict[str, List[Any]] = defaultdict(list)
        if shown:
            for p in live_rows(
                AgreementPartyModel,
                self.model_registry,
                where=lambda db: [db.agreement_id.in_(shown)],
            ):
                parties[p.agreement_id].append(p)
            for t in live_rows(
                AgreementTermModel,
                self.model_registry,
                where=lambda db: [db.agreement_id.in_(shown)],
            ):
                terms[t.agreement_id].append(t)
        return AgreementList(
            agreements=[
                _entry(a, parties[a.id], terms[a.id])
                for a in sorted(found, key=lambda a: a.title.lower())
            ]
        )

    @custom_route(
        method="GET",
        path="/mine",
        output_model=AgreementList,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="The agreements you are party to",
        expose_in=(ExposeIn.REST,),
    )
    def mine_route(self) -> AgreementList:
        return self._mine()

    @custom_route(
        method="POST",
        path="",
        input_model=AgreementStart,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Start an agreement with the people named",
        expose_in=(ExposeIn.REST,),
    )
    def start_route(self, body: AgreementStart) -> AgreementEntry:
        me = self._me
        others = list(dict.fromkeys(u for u in body.party_user_ids if u != me))
        for user_id in others:
            require_visible_user(self.model_registry, me, user_id)
        agreement = create_as(
            AgreementModel,
            self.model_registry,
            me,
            title=body.title.strip(),
            revisit_on=body.revisit_on,
            version=1,
        )
        for user_id in [me, *others]:
            create_as(
                AgreementPartyModel,
                self.model_registry,
                root_id(),
                agreement_id=agreement.id,
                user_id=user_id,
            )
        return self._shown(agreement.id)

    @custom_route(
        method="POST",
        path="/{agreement_id}/details",
        input_model=AgreementChange,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Rename it, or change when to revisit it",
        expose_in=(ExposeIn.REST,),
    )
    def change_route(self, agreement_id: str, body: AgreementChange) -> AgreementEntry:
        agreement, _ = self._party_to(agreement_id)
        self._held(agreement)
        fields: dict[str, Any] = {}
        if body.title is not None:
            fields["title"] = body.title.strip()
        if body.clear_revisit:
            fields["revisit_on"] = None
        elif body.revisit_on is not None:
            fields["revisit_on"] = body.revisit_on
        if fields:
            root_update(AgreementModel, self.model_registry, agreement.id, **fields)
        return self._shown(agreement.id)

    @custom_route(
        method="POST",
        path="/{agreement_id}/remove",
        input_model=NoDetails,
        output_model=AgreementList,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Delete an agreement you started, for everyone in it",
        expose_in=(ExposeIn.REST,),
    )
    def remove_route(self, agreement_id: str, body: NoDetails) -> AgreementList:
        try:
            agreement, _ = self._owned(agreement_id)
        except HTTPException as missing:
            # The agreement went but its erase stopped part way: removing it
            # again finishes the erase for the person who started it.
            if missing.status_code != 404 or not self._erased_by_me(agreement_id):
                raise
            erase_agreement(agreement_id, self.model_registry)
            return self._mine()
        self._held(agreement)
        erase_agreement(agreement.id, self.model_registry)
        return self._mine()

    @custom_route(
        method="POST",
        path="/{agreement_id}/parties",
        input_model=PartyRequest,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Add someone to an agreement you started",
        expose_in=(ExposeIn.REST,),
    )
    def add_party_route(self, agreement_id: str, body: PartyRequest) -> AgreementEntry:
        agreement, parties = self._owned(agreement_id)
        self._held(agreement)
        require_visible_user(self.model_registry, self._me, body.user_id)
        if body.user_id in {str(p.user_id) for p in parties}:
            raise HTTPException(status_code=409, detail="They are already in it")
        if len(parties) >= MAX_PARTIES:
            raise HTTPException(
                status_code=409, detail="An agreement has room for twelve people"
            )
        create_as(
            AgreementPartyModel,
            self.model_registry,
            root_id(),
            agreement_id=agreement.id,
            user_id=body.user_id,
        )
        # Someone new has not confirmed it, so it is no longer in effect until they do.
        return self._shown(agreement.id)

    @custom_route(
        method="POST",
        path="/{agreement_id}/parties/remove",
        input_model=PartyRequest,
        output_model=AgreementList,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Leave an agreement, or (its owner) take someone out of it",
        expose_in=(ExposeIn.REST,),
    )
    def remove_party_route(
        self, agreement_id: str, body: PartyRequest
    ) -> AgreementList:
        agreement, parties = self._party_to(agreement_id)
        self._held(agreement)
        owner = str(agreement.created_by_user_id)
        if body.user_id != self._me and self._me != owner:
            raise HTTPException(
                status_code=403,
                detail="Only the person who started it can take someone out",
            )
        if body.user_id == owner:
            raise HTTPException(
                status_code=409,
                detail="The person who started it deletes it instead of leaving",
            )
        if body.user_id not in {str(p.user_id) for p in parties}:
            raise HTTPException(status_code=404, detail="They are not in it")
        root_delete(
            AgreementPartyModel,
            self.model_registry,
            where=lambda db: [
                db.agreement_id == agreement.id,
                db.user_id == body.user_id,
            ],
        )
        return self._mine()

    @custom_route(
        method="POST",
        path="/{agreement_id}/terms",
        input_model=TermRequest,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Add a term: something agreed, a like or a limit",
        expose_in=(ExposeIn.REST,),
    )
    def add_term_route(self, agreement_id: str, body: TermRequest) -> AgreementEntry:
        agreement, _ = self._party_to(agreement_id)
        self._held(agreement)
        terms = self._terms(agreement.id)
        if len(terms) >= MAX_TERMS:
            raise HTTPException(
                status_code=409,
                detail="That agreement has as many terms as it can hold",
            )
        create_as(
            AgreementTermModel,
            self.model_registry,
            self._me,
            agreement_id=agreement.id,
            kind=_kind(body.kind),
            text=body.text.strip(),
            position=max((t.position for t in terms), default=-1) + 1,
            written_by=self._me,
        )
        return self._changed(agreement)

    @custom_route(
        method="POST",
        path="/terms/{term_id}",
        input_model=TermChange,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Reword a term, or change what kind it is",
        expose_in=(ExposeIn.REST,),
    )
    def change_term_route(self, term_id: str, body: TermChange) -> AgreementEntry:
        agreement, term = self._term(term_id)
        self._held(agreement)
        fields: dict[str, Any] = {}
        if body.kind is not None and _kind(body.kind) != term.kind:
            fields["kind"] = body.kind
        if body.text is not None and body.text.strip() != term.text:
            fields["text"] = body.text.strip()
        if not fields:
            return self._shown(agreement.id)
        root_update(
            AgreementTermModel,
            self.model_registry,
            term.id,
            **fields,
            written_by=self._me,
        )
        return self._changed(agreement)

    @custom_route(
        method="POST",
        path="/terms/{term_id}/remove",
        input_model=NoDetails,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Take a term out",
        expose_in=(ExposeIn.REST,),
    )
    def remove_term_route(self, term_id: str, body: NoDetails) -> AgreementEntry:
        agreement, term = self._term(term_id)
        self._held(agreement)
        root_delete(
            AgreementTermModel, self.model_registry, where=lambda db: [db.id == term.id]
        )
        return self._changed(agreement)

    @custom_route(
        method="POST",
        path="/{agreement_id}/confirm",
        input_model=NoDetails,
        output_model=AgreementEntry,
        authentication_type="jwt",
        openapi_tags=("Agreements",),
        summary="Confirm the agreement as it stands",
        expose_in=(ExposeIn.REST,),
    )
    def confirm_route(self, agreement_id: str, body: NoDetails) -> AgreementEntry:
        agreement, parties = self._party_to(agreement_id)
        # A confirmation means only the version the party read: it names it.
        if not CONFIRM_REQUIRES_IF_MATCH and not route_if_match_sent():
            _warn_unnamed_confirm()
        self._held(agreement, required=CONFIRM_REQUIRES_IF_MATCH)
        (mine,) = [p for p in parties if str(p.user_id) == self._me]
        root_update(
            AgreementPartyModel,
            self.model_registry,
            mine.id,
            confirmed_version=agreement.version,
        )
        return self._shown(agreement.id)


AgreementModel.Manager = AgreementManager
AgreementPartyModel.Manager = AgreementPartyManager
AgreementTermModel.Manager = AgreementTermManager


def erase_agreement(agreement_id: str, model_registry: Any) -> None:
    """An agreement goes, with its parties and terms, in one unit of work:
    all of it or none. The agreement row goes first, so a delete refused
    there (a stale If-Match) stops before anything else is touched. Safe to
    run again on an agreement already gone: it deletes what is left."""
    with model_registry.database_manager.unit_of_work():
        root_delete(
            AgreementModel, model_registry, where=lambda db: [db.id == agreement_id]
        )
        root_delete(
            AgreementTermModel,
            model_registry,
            where=lambda db: [db.agreement_id == agreement_id],
        )
        root_delete(
            AgreementPartyModel,
            model_registry,
            where=lambda db: [db.agreement_id == agreement_id],
        )


def erase_agreements(user_id: str, model_registry: Any) -> None:
    """A deleted account's agreements go, for everyone in them; it leaves
    other people's. Terms it wrote in those stay: they belong to the
    agreement. One unit of work, so a failure leaves nothing half-erased;
    safe to run twice."""
    with model_registry.database_manager.unit_of_work():
        for agreement in live_rows(
            AgreementModel,
            model_registry,
            where=lambda db: [db.created_by_user_id == user_id],
        ):
            erase_agreement(agreement.id, model_registry)
        root_delete(
            AgreementPartyModel,
            model_registry,
            where=lambda db: [db.user_id == user_id],
        )


def export_agreements(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """The agreements a user made or is a party to, with their terms, and
    the user's own party records."""
    parties = live_rows(
        AgreementPartyModel, model_registry, where=lambda db: [db.user_id == user_id]
    )
    joined = [p.agreement_id for p in parties]
    agreements = live_rows(
        AgreementModel,
        model_registry,
        where=lambda db: [(db.created_by_user_id == user_id) | (db.id.in_(joined))],
    )
    ids = [a.id for a in agreements]
    return {
        "agreements": agreements,
        "terms": live_rows(
            AgreementTermModel,
            model_registry,
            where=lambda db: [db.agreement_id.in_(ids)],
        ),
        "parties": parties,
    }


register_eraser("agreements", erase_agreements)
register_exporter("agreements", export_agreements)


ALL_MODELS: List[type] = [AgreementModel, AgreementPartyModel, AgreementTermModel]

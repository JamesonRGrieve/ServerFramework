# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared watch-lists, and tonight's pick from them.

A watch-list belongs to the account that keeps it; the keeper adds the
people it is shared with. Everyone on it (keeper and members) adds titles
from the media catalogue (by media id; the server looks each one up, so a
list holds only real titles), marks the ones they want to see, and marks a
title watched. Tonight's pick is an unwatched title everyone on the list
wants, else one the most of them want; among equals it is chosen at random,
the same choice for everyone that day.

Access follows the list, as conversations' does. Its keeper holds it, and
each member added is granted view and edit on it (a Permission row,
acl_rbac), so they read it and add to it. Members, titles and wants
inherit access from the list (``permission_references``), and every route
reads and writes them as the requester. Who changes who is on a list (its
keeper) and who takes a title off (the keeper, or whoever added it) stay
each route's own rule; what a member takes back of their own (leaving, a
want, a title they added) the server deletes after that rule.

Routes on ``/v1/watch-lists``: ``GET /search`` (the catalogue), ``GET
/mine``, ``POST /`` (start a list), ``POST /{list_id}/members``, ``POST
/{list_id}/members/{user_id}/remove``, ``POST /{list_id}/titles``, ``POST
/titles/{title_id}/want``, ``POST /titles/{title_id}/watched``, ``POST
/titles/{title_id}/remove`` and ``GET /{list_id}/pick``. They are actions on
a shared list rather than writes to a versioned row: two people acting at
once lose nothing.
"""

from __future__ import annotations

import hashlib
import random
from datetime import date, datetime, timezone
from typing import Any, ClassVar, Dict, List, Optional, Set, Type, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel as ResponseModel
from pydantic import Field

from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    InvalidInputExternalError,
    RateLimitExternalError,
)
from zephyrex.extensions.media.EXT_Media import MEDIA_KINDS, EXT_Media
from zephyrex.extensions.privacy.Erasure import register_eraser
from zephyrex.extensions.privacy.Export import register_exporter
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.logic.UserVisibility import require_visible_user
from zephyrex.logic.RootAccess import (
    Where,
    create_as,
    db_for,
    live_rows,
    root_delete,
    root_id,
    root_update,
)
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.lib.Preconditions import check_route_row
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

WATCH_LISTS_PREFIX = "/v1/watch-lists"
# A member's grant names the list by its table (Permission.resource_type).
WATCH_LISTS_RESOURCE = "watch_lists"
MAX_NAME = 100
MAX_MEMBERS = 20
MAX_TITLES = 200
MAX_QUERY = 200
SEARCH_RESULTS = 10
HTTP_SERVER_ERROR = 500
CATALOGUE_SILENT = "The film catalogue did not answer; try again shortly"


class WatchListModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    Manager: ClassVar[Type["WatchListManager"]]
    name: str = Field(..., description="What the list is called, e.g. 'Movie night'")

    table_comment: ClassVar[str] = (
        "Watch-lists, kept by their keeper and shared with members"
    )

    class Create(BaseModel):
        name: str = Field(..., min_length=1, max_length=MAX_NAME)

    class Update(BaseModel):
        name: Optional[str] = Field(None, min_length=1, max_length=MAX_NAME)

    class Search(ApplicationModel.Search):
        name: Optional[StringSearchModel] = None


class WatchListMemberModel(
    ApplicationModel,
    UpdateMixinModel,
    WatchListModel.Reference,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["WatchListManager"]]
    user_id: str = Field(..., description="An account the list is shared with")

    table_comment: ClassVar[str] = "Whom each watch-list is shared with"
    permission_references: ClassVar[List[str]] = ["watch_list"]

    class Create(BaseModel, WatchListModel.Reference.ID):
        user_id: str

    class Update(BaseModel):
        user_id: Optional[str] = None

    class Search(ApplicationModel.Search, WatchListModel.Reference.ID.Search):
        pass


class WatchListTitleModel(
    ApplicationModel,
    UpdateMixinModel,
    WatchListModel.Reference,
    metaclass=ModelMeta,
):
    Manager: ClassVar[Type["WatchListManager"]]
    media_id: str = Field(..., description="The catalogue's id, e.g. tmdb:movie:603")
    title: str = Field(..., description="As the catalogue names it")
    kind: str = Field(..., description="movie, tv or video")
    year: Optional[int] = Field(None, description="The year it came out")
    overview: Optional[str] = Field(None, description="What it is about")
    url: Optional[str] = Field(None, description="Its page at the catalogue")
    image: Optional[str] = Field(None, description="Its poster or thumbnail")
    watched_on: Optional[date] = Field(None, description="When the list watched it")

    table_comment: ClassVar[str] = "The titles on each watch-list"
    permission_references: ClassVar[List[str]] = ["watch_list"]

    class Create(BaseModel, WatchListModel.Reference.ID):
        media_id: str
        title: str
        kind: str
        year: Optional[int] = None
        overview: Optional[str] = None
        url: Optional[str] = None
        image: Optional[str] = None
        watched_on: Optional[date] = None

    class Update(BaseModel):
        watched_on: Optional[date] = None

    class Search(ApplicationModel.Search, WatchListModel.Reference.ID.Search):
        pass


class WatchListWantModel(
    ApplicationModel,
    UpdateMixinModel,
    WatchListTitleModel.Reference,
    metaclass=ModelMeta,
):
    """Someone wants to see a title: the row's creator."""

    Manager: ClassVar[Type["WatchListManager"]]

    table_comment: ClassVar[str] = "Who wants to see each title on a watch-list"
    permission_references: ClassVar[List[str]] = ["watch_list_title"]

    class Create(BaseModel, WatchListTitleModel.Reference.ID):
        pass

    class Update(BaseModel):
        pass

    class Search(ApplicationModel.Search, WatchListTitleModel.Reference.ID.Search):
        pass


class MediaItem(ResponseModel):
    id: str
    title: str
    kind: str
    year: Optional[int] = None
    overview: Optional[str] = None
    url: Optional[str] = None
    image: Optional[str] = None


class MediaList(ResponseModel):
    results: List[MediaItem]


class TitleEntry(MediaItem):
    title_id: str
    added_by: Optional[str] = None
    watched_on: Optional[date] = None
    wanted_by: List[str]
    updated_at: Optional[datetime] = Field(
        None,
        description="The title's version: a want, watched or removal names it "
        "in If-Match; every want, watched mark or unmark moves it",
    )


class WatchListEntry(ResponseModel):
    id: str
    name: str
    keeper_id: str
    member_ids: List[str]
    titles: List[TitleEntry]
    updated_at: Optional[datetime] = Field(
        None,
        description="The list's version: taking someone off names it in "
        "If-Match; adding or taking off a member moves it",
    )


class WatchLists(ResponseModel):
    lists: List[WatchListEntry]


class NewList(ResponseModel):
    name: str = Field(..., min_length=1, max_length=MAX_NAME)


class NewMember(ResponseModel):
    user_id: str = Field(..., min_length=1)


class NewTitle(ResponseModel):
    media_id: str = Field(..., min_length=1)


class NoDetails(ResponseModel):
    """The body of an action that needs nothing more than its path."""


class Want(ResponseModel):
    want: bool


class Watched(ResponseModel):
    watched: bool


class Pick(ResponseModel):
    title: Optional[TitleEntry] = Field(
        None, description="None when nothing unwatched is wanted"
    )
    everyone: bool = Field(False, description="Everyone on the list wants it")
    wanted_by: int = 0
    of: int = Field(..., description="How many are on the list")


def tonight(titles: List[TitleEntry], people: int, list_id: str, today: date) -> Pick:
    """Tonight's pick from ``titles``: unwatched ones everyone (``people``)
    wants, else those the most want; among equals, one chosen by the day, so
    everyone on the list sees the same pick until tomorrow."""
    unwatched = [
        title for title in titles if title.watched_on is None and title.wanted_by
    ]
    if not unwatched:
        return Pick(of=people)
    most = max(len(title.wanted_by) for title in unwatched)
    best = sorted(
        (title for title in unwatched if len(title.wanted_by) == most),
        key=lambda t: t.title_id,
    )
    seed = int(
        hashlib.sha256(f"{list_id}:{today.isoformat()}".encode()).hexdigest(), 16
    )
    chosen = random.Random(seed).choice(best)
    return Pick(title=chosen, everyone=most >= people, wanted_by=most, of=people)


def catalogue_refusal(err: Exception) -> HTTPException:
    """The catalogue failing, as an answer a person can act on."""
    if isinstance(err, InvalidInputExternalError):
        return HTTPException(status_code=422, detail=str(err))
    if isinstance(err, RateLimitExternalError):
        return HTTPException(
            status_code=429, detail="The film catalogue is busy; try again shortly"
        )
    logger.warning("media: the catalogue failed: %s", err)
    return HTTPException(status_code=502, detail=CATALOGUE_SILENT)


async def _asked(asking: Any) -> Any:
    try:
        return await asking
    except BaseExternalError as err:
        raise catalogue_refusal(err) from err
    except HTTPException as err:
        if err.status_code < HTTP_SERVER_ERROR:
            raise
        raise catalogue_refusal(err) from err


def _item(found: Dict[str, Any]) -> MediaItem:
    return MediaItem(
        id=str(found["id"]),
        title=str(found.get("title") or ""),
        kind=str(found.get("kind") or ""),
        year=found.get("year"),
        overview=found.get("overview") or None,
        url=found.get("url"),
        image=found.get("image"),
    )


RowT = TypeVar("RowT")


class WatchListManager(AbstractBLLManager, RouterMixin):
    """``/v1/watch-lists``: the lists someone keeps or is on."""

    _model = WatchListModel
    prefix: ClassVar[Optional[str]] = WATCH_LISTS_PREFIX
    tags: ClassVar[Optional[List[str]]] = ["Watch lists"]
    routes_to_register: ClassVar[Optional[List[RouteType]]] = []

    @property
    def _me(self) -> str:
        return str(self.requester.id)

    def _rows(self, model: Type[RowT], where: Where) -> List[RowT]:
        """The live rows of ``model`` matching ``where(db)`` that the
        requester may see: a list they keep or were granted, and the rows
        that inherit from it."""
        db = db_for(model, self.model_registry)
        return list(
            db.list(
                requester_id=self._me,
                model_registry=self.model_registry,
                filters=where(db),
                return_type="dto",
                override_dto=model,
            )
            or []
        )

    def _add(self, model: Type[RowT], **fields: Any) -> RowT:
        """A new row, made by the requester: one that references a list (or
        a title on it) needs edit rights on that list."""
        return create_as(model, self.model_registry, self._me, **fields)

    def _drop(self, model: Any, where: Where, *, own: bool = False) -> None:
        """Delete the rows of ``model`` matching ``where``. The keeper holds
        every right on their list and deletes as themselves. A member holds
        view and edit, not delete: what a route lets them take back of their
        own (leaving, a want, a title they added) is passed ``own=True``,
        after the route's own rule, and is deleted by the server."""
        if own:
            root_delete(model, self.model_registry, where=where)
            return
        db = db_for(model, self.model_registry)
        for row in self._rows(model, where):
            db.delete(
                requester_id=self._me, model_registry=self.model_registry, id=row.id
            )

    def _members(self, list_id: str) -> List[str]:
        return self._members_of([list_id])[list_id]

    def _members_of(self, list_ids: List[str]) -> Dict[str, List[str]]:
        """Who is on each list, in one read however many lists."""
        found: Dict[str, List[str]] = {list_id: [] for list_id in list_ids}
        if found:
            for member in self._rows(
                WatchListMemberModel, lambda db: [db.watch_list_id.in_(list_ids)]
            ):
                found[str(member.watch_list_id)].append(str(member.user_id))
        return found

    def _list(self, list_id: str) -> tuple[Any, Set[str]]:
        """The list and everyone on it, if the requester may see it (they
        keep it or were granted it); else 404."""
        found = self._rows(WatchListModel, lambda db: [db.id == list_id])
        if not found:
            raise HTTPException(status_code=404, detail="Watch-list not found")
        everyone = {str(found[0].created_by_user_id), *self._members(list_id)}
        return found[0], everyone

    def _keeps(self, watch_list: Any) -> bool:
        return str(watch_list.created_by_user_id) == self._me

    def _kept(self, list_id: str) -> Any:
        watch_list, _ = self._list(list_id)
        if not self._keeps(watch_list):
            raise HTTPException(
                status_code=403, detail="Only the list's keeper changes who is on it"
            )
        return watch_list

    def _title(self, title_id: str) -> Any:
        """The title, if the requester may see its list; else 404."""
        found = self._rows(WatchListTitleModel, lambda db: [db.id == title_id])
        if not found:
            raise HTTPException(status_code=404, detail="Title not found")
        return found[0]

    def _titles(self, list_id: str) -> List[TitleEntry]:
        return self._titles_of([list_id])[list_id]

    def _titles_of(self, list_ids: List[str]) -> Dict[str, List[TitleEntry]]:
        """The titles on each list and who wants them, in one read each
        however many lists."""
        found: Dict[str, List[TitleEntry]] = {list_id: [] for list_id in list_ids}
        titles = (
            self._rows(WatchListTitleModel, lambda db: [db.watch_list_id.in_(list_ids)])
            if found
            else []
        )
        ids = [title.id for title in titles]
        wants: Dict[str, List[str]] = {}
        if ids:
            for want in self._rows(
                WatchListWantModel, lambda db: [db.watch_list_title_id.in_(ids)]
            ):
                wants.setdefault(str(want.watch_list_title_id), []).append(
                    str(want.created_by_user_id)
                )
        for title in sorted(titles, key=lambda t: t.created_at or datetime.min):
            found[str(title.watch_list_id)].append(
                TitleEntry(
                    title_id=title.id,
                    id=title.media_id,
                    title=title.title,
                    kind=title.kind,
                    year=title.year,
                    overview=title.overview,
                    url=title.url,
                    image=title.image,
                    added_by=title.created_by_user_id,
                    watched_on=title.watched_on,
                    wanted_by=sorted(wants.get(title.id, [])),
                    updated_at=title.updated_at or title.created_at,
                )
            )
        return found

    def _entry(self, watch_list: Any) -> WatchListEntry:
        return self._entries([watch_list])[0]

    def _entries(self, lists: List[Any]) -> List[WatchListEntry]:
        ids = [str(watch_list.id) for watch_list in lists]
        members, titles = self._members_of(ids), self._titles_of(ids)
        return [
            WatchListEntry(
                id=watch_list.id,
                name=watch_list.name,
                keeper_id=str(watch_list.created_by_user_id),
                member_ids=sorted(members[str(watch_list.id)]),
                titles=titles[str(watch_list.id)],
                updated_at=watch_list.updated_at or watch_list.created_at,
            )
            for watch_list in lists
        ]

    def _title_entry(self, title: Any) -> TitleEntry:
        return next(
            entry
            for entry in self._titles(str(title.watch_list_id))
            if entry.title_id == title.id
        )

    def _title_held(self, title: Any) -> None:
        """A want, watched mark or removal names the title as the client read
        it: a stale If-Match is 412 with the title as it stands, before
        anything is written (a stale "want" no longer flips someone's newer
        choice)."""
        check_route_row(title, lambda: self._title_entry(title).model_dump(mode="json"))

    def _list_held(self, watch_list: Any) -> None:
        """A change to who is on a list names the list as the client read it."""
        check_route_row(
            watch_list, lambda: self._entry(watch_list).model_dump(mode="json")
        )

    def _touch(self, model: Any, row_id: str) -> Any:
        """Move a row's version: a change to what hangs off it is a change
        to it (a want to its title, a member to its list)."""
        return root_update(model, self.model_registry, row_id)

    @custom_route(
        method="GET",
        path="/search",
        output_model=MediaList,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Titles in the catalogue matching a query",
        expose_in=(ExposeIn.REST,),
    )
    async def search_route(self, q: str, kind: Optional[str] = "movie") -> MediaList:
        if not q.strip() or len(q) > MAX_QUERY:
            raise HTTPException(
                status_code=422, detail=f"Search for 1 to {MAX_QUERY} characters"
            )
        if kind is not None and kind not in MEDIA_KINDS:
            raise HTTPException(
                status_code=422, detail=f"kind must be one of {', '.join(MEDIA_KINDS)}"
            )
        found = await _asked(EXT_Media.search_media(q, kind, SEARCH_RESULTS))
        return MediaList(results=[_item(item) for item in found])

    @custom_route(
        method="GET",
        path="/mine",
        output_model=WatchLists,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="The watch-lists you keep or are on",
        expose_in=(ExposeIn.REST,),
    )
    def mine_route(self) -> WatchLists:
        # Every list the requester may see: the ones they keep and the ones
        # they were granted.
        lists = self._rows(WatchListModel, lambda db: [])
        return WatchLists(lists=self._entries(sorted(lists, key=lambda w: w.name)))

    @custom_route(
        method="POST",
        path="",
        input_model=NewList,
        output_model=WatchListEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Start a watch-list that you keep",
        expose_in=(ExposeIn.REST,),
    )
    def start_route(self, body: NewList) -> WatchListEntry:
        return self._entry(self._add(WatchListModel, name=body.name))

    @custom_route(
        method="POST",
        path="/{list_id}/members",
        input_model=NewMember,
        output_model=WatchListEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Share your list with someone",
        expose_in=(ExposeIn.REST,),
    )
    def add_member_route(self, list_id: str, body: NewMember) -> WatchListEntry:
        watch_list = self._kept(list_id)
        self._list_held(watch_list)
        # Only someone the keeper can see: a known id never puts a stranger
        # on the list, nor learns that an account exists.
        require_visible_user(self.model_registry, self._me, body.user_id)
        members = self._members(list_id)
        if body.user_id == self._me or body.user_id in members:
            raise HTTPException(status_code=409, detail="They are already on the list")
        if len(members) >= MAX_MEMBERS:
            raise HTTPException(
                status_code=422,
                detail=f"A list is shared with at most {MAX_MEMBERS} people",
            )
        watch_list = self._touch(WatchListModel, list_id)
        self._add(WatchListMemberModel, watch_list_id=list_id, user_id=body.user_id)
        grant_watch_list(self.model_registry, list_id, body.user_id)
        return self._entry(watch_list)

    @custom_route(
        method="POST",
        path="/{list_id}/members/{user_id}/remove",
        input_model=NoDetails,
        output_model=WatchListEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Take someone off your list, or leave someone else's",
        expose_in=(ExposeIn.REST,),
    )
    def remove_member_route(
        self, list_id: str, user_id: str, body: NoDetails
    ) -> WatchListEntry:
        watch_list, _ = self._list(list_id)
        self._list_held(watch_list)
        keeper = self._keeps(watch_list)
        if not keeper and user_id != self._me:
            raise HTTPException(
                status_code=403, detail="Only the list's keeper changes who is on it"
            )
        # Read while the requester still may: one who leaves cannot after.
        before = self._entry(self._touch(WatchListModel, list_id))
        self._drop(
            WatchListMemberModel,
            lambda db: [db.watch_list_id == list_id, db.user_id == user_id],
            own=not keeper,
        )
        revoke_watch_list(self.model_registry, list_id, user_id)
        return before.model_copy(
            update={"member_ids": [m for m in before.member_ids if m != user_id]}
        )

    @custom_route(
        method="POST",
        path="/{list_id}/titles",
        input_model=NewTitle,
        output_model=TitleEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Add a title from the catalogue; you want to see it",
        expose_in=(ExposeIn.REST,),
    )
    async def add_title_route(self, list_id: str, body: NewTitle) -> TitleEntry:
        await call_off_loop(self._require_room, list_id, body.media_id)
        found = _item(await _asked(EXT_Media.get_media_info(body.media_id)))
        added: TitleEntry = await call_off_loop(self._add_wanted, list_id, found)
        return added

    def _require_room(self, list_id: str, media_id: str) -> None:
        """The requester's list, with room for a title not yet on it."""
        self._list(list_id)
        titles = self._rows(
            WatchListTitleModel, lambda db: [db.watch_list_id == list_id]
        )
        if any(title.media_id == media_id for title in titles):
            raise HTTPException(
                status_code=409, detail="That title is already on the list"
            )
        if len(titles) >= MAX_TITLES:
            raise HTTPException(
                status_code=422, detail=f"A list holds at most {MAX_TITLES} titles"
            )

    def _add_wanted(self, list_id: str, found: Any) -> TitleEntry:
        """The title, on the list and wanted by the requester."""
        title = self._add(
            WatchListTitleModel,
            watch_list_id=list_id,
            media_id=found.id,
            title=found.title,
            kind=found.kind,
            year=found.year,
            overview=found.overview,
            url=found.url,
            image=found.image,
        )
        self._add(WatchListWantModel, watch_list_title_id=title.id)
        return next(
            entry for entry in self._titles(list_id) if entry.title_id == title.id
        )

    @custom_route(
        method="POST",
        path="/titles/{title_id}/want",
        input_model=Want,
        output_model=TitleEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Say whether you want to see a title",
        expose_in=(ExposeIn.REST,),
    )
    def want_route(self, title_id: str, body: Want) -> TitleEntry:
        title = self._title(title_id)
        self._title_held(title)
        mine = self._rows(
            WatchListWantModel,
            lambda db: [
                db.watch_list_title_id == title_id,
                db.created_by_user_id == self._me,
            ],
        )
        if body.want != bool(mine):
            self._touch(WatchListTitleModel, title_id)
        if body.want and not mine:
            self._add(WatchListWantModel, watch_list_title_id=title_id)
        if not body.want and mine:
            # Their own wants only (the rows found above).
            self._drop(
                WatchListWantModel,
                lambda db: [db.id.in_([want.id for want in mine])],
                own=True,
            )
        return next(
            entry
            for entry in self._titles(str(title.watch_list_id))
            if entry.title_id == title_id
        )

    @custom_route(
        method="POST",
        path="/titles/{title_id}/watched",
        input_model=Watched,
        output_model=TitleEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Mark a title watched, or not yet",
        expose_in=(ExposeIn.REST,),
    )
    def watched_route(self, title_id: str, body: Watched) -> TitleEntry:
        title = self._title(title_id)
        self._title_held(title)
        db_for(WatchListTitleModel, self.model_registry).update(
            requester_id=self._me,
            model_registry=self.model_registry,
            id=title_id,
            new_properties={
                "watched_on": (
                    datetime.now(timezone.utc).date() if body.watched else None
                )
            },
        )
        return next(
            entry
            for entry in self._titles(str(title.watch_list_id))
            if entry.title_id == title_id
        )

    @custom_route(
        method="POST",
        path="/titles/{title_id}/remove",
        input_model=NoDetails,
        output_model=WatchListEntry,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Take a title off the list (its keeper, or whoever added it)",
        expose_in=(ExposeIn.REST,),
    )
    def remove_title_route(self, title_id: str, body: NoDetails) -> WatchListEntry:
        title = self._title(title_id)
        self._title_held(title)
        watch_list, _ = self._list(str(title.watch_list_id))
        keeper = self._keeps(watch_list)
        if not keeper and str(title.created_by_user_id) != self._me:
            raise HTTPException(
                status_code=403,
                detail="The keeper, or whoever added it, takes a title off",
            )
        self._drop(
            WatchListWantModel,
            lambda db: [db.watch_list_title_id == title_id],
            own=not keeper,
        )
        self._drop(WatchListTitleModel, lambda db: [db.id == title_id], own=not keeper)
        return self._entry(watch_list)

    @custom_route(
        method="GET",
        path="/{list_id}/pick",
        output_model=Pick,
        authentication_type="jwt",
        openapi_tags=("Watch lists",),
        summary="Tonight's pick: something everyone on the list wants to see",
        expose_in=(ExposeIn.REST,),
    )
    def pick_route(self, list_id: str) -> Pick:
        watch_list, everyone = self._list(list_id)
        return tonight(
            self._titles(list_id), len(everyone), watch_list.id, date.today()
        )


WatchListModel.Manager = WatchListManager
WatchListMemberModel.Manager = WatchListManager
WatchListTitleModel.Manager = WatchListManager
WatchListWantModel.Manager = WatchListManager


def _permission_model() -> Any:
    from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionModel

    return PermissionModel


def grant_watch_list(model_registry: Any, list_id: str, user_id: str) -> None:
    """A member's grant on a list: view it, and edit what is on it (add
    titles and wants, mark one watched). Not delete: what a member may take
    back is each route's rule. Written by the server, as the keeper's
    sharing is checked before it."""
    from zephyrex.extensions.acl_rbac.BLL_ACL import PermissionManager

    PermissionManager(requester_id=root_id(), model_registry=model_registry).create(
        resource_type=WATCH_LISTS_RESOURCE,
        resource_id=list_id,
        user_id=user_id,
        can_view=True,
        can_edit=True,
    )


def revoke_watch_list(model_registry: Any, list_id: str, user_id: str) -> None:
    _drop_grants(
        model_registry, lambda db: [db.resource_id == list_id, db.user_id == user_id]
    )


def _drop_grants(model_registry: Any, where: Where) -> None:
    root_delete(
        _permission_model(),
        model_registry,
        where=lambda db: [db.resource_type == WATCH_LISTS_RESOURCE, *where(db)],
    )


def erase_watch_lists(user_id: str, model_registry: Any) -> None:
    """A deleted account's lists go with their titles, members and wants;
    it leaves the lists it was on, and its wants go. Titles it added to
    others' lists stay theirs. Safe to run twice."""
    kept = [
        w.id
        for w in live_rows(
            WatchListModel,
            model_registry,
            where=lambda db: [db.created_by_user_id == user_id],
        )
    ]
    titles = [
        t.id
        for t in live_rows(
            WatchListTitleModel,
            model_registry,
            where=lambda db: [db.watch_list_id.in_(kept)],
        )
    ]
    doomed = [
        (
            WatchListWantModel,
            lambda db: [
                (db.watch_list_title_id.in_(titles))
                | (db.created_by_user_id == user_id)
            ],
        ),
        (WatchListTitleModel, lambda db: [db.watch_list_id.in_(kept)]),
        (
            WatchListMemberModel,
            lambda db: [(db.watch_list_id.in_(kept)) | (db.user_id == user_id)],
        ),
        (WatchListModel, lambda db: [db.created_by_user_id == user_id]),
    ]
    for model, conditions in doomed:
        root_delete(model, model_registry, where=conditions)
    _drop_grants(
        model_registry,
        lambda db: [(db.resource_id.in_(kept)) | (db.user_id == user_id)],
    )


def export_watch_lists(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """A user's watch lists with their titles and members, the lists they
    are on, and their wants: what erasing them would remove."""
    lists = live_rows(
        WatchListModel,
        model_registry,
        where=lambda db: [db.created_by_user_id == user_id],
    )
    owned = [w.id for w in lists]
    return {
        "watch_lists": lists,
        "titles": live_rows(
            WatchListTitleModel,
            model_registry,
            where=lambda db: [db.watch_list_id.in_(owned)],
        ),
        "members": live_rows(
            WatchListMemberModel,
            model_registry,
            where=lambda db: [(db.watch_list_id.in_(owned)) | (db.user_id == user_id)],
        ),
        "wants": live_rows(
            WatchListWantModel,
            model_registry,
            where=lambda db: [db.created_by_user_id == user_id],
        ),
    }


register_eraser("media", erase_watch_lists)
register_exporter("media", export_watch_lists)


ALL_MODELS: List[type] = [
    WatchListModel,
    WatchListMemberModel,
    WatchListTitleModel,
    WatchListWantModel,
]

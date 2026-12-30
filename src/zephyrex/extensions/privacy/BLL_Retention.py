# SPDX-License-Identifier: AGPL-3.0-or-later
"""What erasure keeps back, and for how long: retention and legal holds.

Some laws require data to be kept after its owner deletes their account
(payment records for years, health records for six). Two settings, checked
when the app boots so a typo never silently erases what a law says to keep:

* ``PRIVACY_ERASURE``: ``immediate`` (the default) runs every eraser when an
  account is deleted; ``off`` runs none of the data erasers (the account is
  still signed out: its sessions and credentials always go).
* ``PRIVACY_ERASURE_RETAIN``: per eraser (the name it was registered under),
  how many days to keep its data first, or ``forever``:
  ``payment=2555,agreements=forever,health=2190``.

A retained eraser is skipped at deletion and recorded as pending
(``privacy_pending_erasures``); a daily service runs each when it falls due.
The account's deletion is never held up by retention.

``retention_for(eraser, user_id)`` makes each decision. It reads the setting
by default; an app whose users fall under different laws replaces it
(``set_retention_for``), e.g. to look at the user's region.

A legal hold (``privacy_legal_holds``) keeps everything of one user: while it
is in place nothing of theirs is erased, at deletion or later, and Purge
removes none of their rows. Placing and releasing a hold is ROOT's alone, with
a reason; both are recorded (the hold row itself, never deleted, a warning in
the log, and the audit log when meta_logging is loaded). A release that cannot
be audited is refused, and the hold stays.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, ClassVar, Dict, FrozenSet, List, Optional

from fastapi import HTTPException
from pydantic import BaseModel as ResponseModel
from pydantic import Field

from zephyrex.extensions.privacy.Retention import FOREVER, Due, as_utc
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Logging import logger
from zephyrex.lib.Preconditions import check_route_row
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    UpdateMixinModel,
)
from zephyrex.logic.LegalHolds import held_users_slot
from zephyrex.logic.RootAccess import (
    create_as,
    db_for,
    live_row,
    live_rows,
    root_delete,
    root_id,
    root_update,
)
from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex

MAX_REASON = 2_000

# -- Records ------------------------------------------------------------------


class PrivacyPendingErasureModel(
    ApplicationModel, UpdateMixinModel, metaclass=ModelMeta
):
    """An eraser kept back when an account was deleted, and when it runs."""

    user_id: str = Field(..., description="The deleted account")
    eraser: str = Field(..., description="The eraser kept back")
    due_at: Optional[datetime] = Field(
        None, description="When it runs; none: kept for good"
    )
    table_comment: ClassVar[str] = (
        "Erasures kept back by retention, run when they fall due"
    )
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(name="ix_privacy_pending_erasures_user_id", columns=("user_id",)),
    )

    class Create(BaseModel):
        user_id: str
        eraser: str
        due_at: Optional[datetime] = None

    class Update(BaseModel):
        due_at: Optional[datetime] = None


class PrivacyLegalHoldModel(ApplicationModel, UpdateMixinModel, metaclass=ModelMeta):
    """A legal hold on one user's data: who placed it and why, and who
    released it and why. Never deleted: it is the hold's own record."""

    user_id: str = Field(..., description="The user whose data is held")
    reason: str = Field(..., description="Why it was placed")
    released_at: Optional[datetime] = Field(
        None, description="When it was released; none: in place"
    )
    released_by_user_id: Optional[str] = Field(None, description="Who released it")
    release_reason: Optional[str] = Field(None, description="Why it was released")
    table_comment: ClassVar[str] = (
        "Legal holds: while one is in place, nothing of its user is erased or purged"
    )
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(name="ix_privacy_legal_holds_user_id", columns=("user_id",)),
    )

    class Create(BaseModel):
        user_id: str
        reason: str

    class Update(BaseModel):
        released_at: Optional[datetime] = None
        released_by_user_id: Optional[str] = None
        release_reason: Optional[str] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record_pending(model_registry: Any, user_id: str, due: Dict[str, Due]) -> None:
    """Keep back ``due``'s erasers for ``user_id``, each until its moment (or
    for good). Recording one again moves its moment."""
    for eraser, when in due.items():
        due_at = None if when == FOREVER else when
        found = live_row(
            PrivacyPendingErasureModel,
            model_registry,
            where=lambda db: [db.user_id == user_id, db.eraser == eraser],
        )
        if found is None:
            create_as(
                PrivacyPendingErasureModel,
                model_registry,
                root_id(),
                user_id=user_id,
                eraser=eraser,
                due_at=due_at,
            )
        else:
            root_update(
                PrivacyPendingErasureModel, model_registry, found.id, due_at=due_at
            )


def retained_for(user_id: str, model_registry: Any) -> Dict[str, Due]:
    """What is still kept of ``user_id``'s data, eraser -> when it goes (an
    aware UTC time, or ``FOREVER``): what a deleted account is told."""
    return {
        row.eraser: FOREVER if row.due_at is None else as_utc(row.due_at)
        for row in live_rows(
            PrivacyPendingErasureModel,
            model_registry,
            where=lambda db: [db.user_id == user_id],
        )
    }


# -- Legal holds --------------------------------------------------------------


class LegalHoldReleaseUnaudited(RuntimeError):
    """A release refused because its audit record could not be written: the
    hold stays, since nobody lifts a hold without a record of who did."""


def held_user_ids(model_registry: Any) -> FrozenSet[str]:
    """Every user a hold is in place on."""
    return frozenset(
        row.user_id
        for row in live_rows(
            PrivacyLegalHoldModel,
            model_registry,
            where=lambda db: [db.released_at.is_(None)],
        )
    )


def _held_where_loaded(model_registry: Any) -> FrozenSet[str]:
    """``held_user_ids`` for ``logic.LegalHolds``: nobody in an app that did
    not load this extension, whose table it does not have."""
    if "privacy" not in model_registry.loaded_extension_names():
        return frozenset()
    return held_user_ids(model_registry)


held_users_slot.register(_held_where_loaded)


def active_hold(model_registry: Any, user_id: str) -> Optional[PrivacyLegalHoldModel]:
    return live_row(
        PrivacyLegalHoldModel,
        model_registry,
        where=lambda db: [db.user_id == user_id, db.released_at.is_(None)],
    )


def _audit(
    model_registry: Any, action: str, user_id: str, by: str, reason: str
) -> None:
    """Record a hold being placed or released: the log always, and the audit
    log when the app loaded meta_logging (raising if that write fails)."""
    logger.warning("privacy %s on %s by %s: %s", action, user_id, by, reason)
    if "meta_logging" not in model_registry.loaded_extension_names():
        return
    from zephyrex.extensions.meta_logging.BLL_Meta_Logging import (
        AuditLogManager,
        AuditLogModel,
    )

    AuditLogManager(
        model_registry=model_registry, requester_id=root_id()
    ).log_audit_event(
        AuditLogModel.Create(
            user_id=by,
            action=action,
            resource_type="user",
            resource_id=user_id,
            additional_data={"reason": reason},
            privacy_impact=True,
        )
    )


def place_hold(
    model_registry: Any, user_id: str, reason: str, by: str
) -> PrivacyLegalHoldModel:
    """Hold ``user_id``'s data, for ``reason``; one already in place is
    refused (409). The hold stands even when the audit log cannot be written
    (that is logged): keeping data is the safe side.

    The check and the insert are one transaction under the purge's lock
    (``Purge.lock_holds``): a purge pass running now finishes first, and
    this returns only once the hold is committed, so every later pass keeps
    the user's rows. Two placements at once cannot both pass the check."""
    import uuid

    from sqlalchemy import select

    from zephyrex.database.AbstractDatabaseEntity import db_to_return_type
    from zephyrex.extensions.privacy.Purge import lock_holds

    db = db_for(PrivacyLegalHoldModel, model_registry)
    session = model_registry.DB.session()
    try:
        lock_holds(session)
        placed = session.execute(
            select(db.id)
            .where(
                db.user_id == user_id,
                db.released_at.is_(None),
                db.deleted_at.is_(None),
            )
            .limit(1)
        ).first()
        if placed is not None:
            raise HTTPException(
                status_code=409, detail=f"{user_id} is already under a legal hold"
            )
        entity = db(
            id=str(uuid.uuid4()), user_id=user_id, reason=reason, created_by_user_id=by
        )
        session.add(entity)
        session.commit()
        session.refresh(entity)
        hold: PrivacyLegalHoldModel = db_to_return_type(  # type: ignore[assignment]
            entity, "dto", PrivacyLegalHoldModel
        )
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    try:
        _audit(model_registry, "legal_hold_placed", user_id, by, reason)
    except Exception:  # noqa: BLE001
        logger.error(
            "The legal hold on %s stands, but its audit record failed",
            user_id,
            exc_info=True,
        )
    return hold


def release_hold(
    model_registry: Any, user_id: str, reason: str, by: str
) -> PrivacyLegalHoldModel:
    """Release the hold on ``user_id`` (404 when there is none): recorded
    first, so a release that cannot be audited leaves the hold in place
    (``LegalHoldReleaseUnaudited``). What fell due meanwhile runs on the next
    daily pass, and Purge takes the user's rows again."""
    hold = active_hold(model_registry, user_id)
    if hold is None:
        raise HTTPException(
            status_code=404, detail=f"{user_id} is not under a legal hold"
        )
    try:
        _audit(model_registry, "legal_hold_released", user_id, by, reason)
    except Exception as exc:
        logger.error(
            "The legal hold on %s stays: its release could not be audited",
            user_id,
            exc_info=True,
        )
        raise LegalHoldReleaseUnaudited(
            f"the release of the hold on {user_id} could not be audited; "
            "the hold stays in place"
        ) from exc
    released: PrivacyLegalHoldModel = root_update(
        PrivacyLegalHoldModel,
        model_registry,
        hold.id,
        released_at=_now(),
        released_by_user_id=by,
        release_reason=reason,
    )
    return released


# -- The daily pass -----------------------------------------------------------


def _account_gone(model_registry: Any, user_id: str) -> bool:
    from zephyrex.logic.BLL_Auth.user import UserModel

    return (
        live_row(UserModel, model_registry, where=lambda db: [db.id == user_id]) is None
    )


def run_due_erasures(
    model_registry: Any,
    erasers: Dict[str, Callable[[str, Any], None]],
    now: Optional[datetime] = None,
) -> Dict[str, List[str]]:
    """Run every kept-back eraser that has fallen due, for an account that is
    deleted and not under a legal hold; a done one stops being pending, a
    failed one stays for the next pass. Says who was erased by what."""
    moment = as_utc(now or _now())
    held = held_user_ids(model_registry)
    loaded = model_registry.loaded_extension_names()
    ran: Dict[str, List[str]] = {}
    for row in live_rows(
        PrivacyPendingErasureModel,
        model_registry,
        where=lambda db: [db.due_at.is_not(None)],
    ):
        if row.user_id in held or row.due_at is None or as_utc(row.due_at) > moment:
            continue
        if not _account_gone(model_registry, row.user_id):
            continue  # Kept back by a deletion that did not go through.
        fn = erasers.get(row.eraser)
        if fn is None or row.eraser not in loaded:
            logger.error(
                "privacy: %s's erasure by %s is due, but no loaded extension "
                "registered that eraser; it stays pending",
                row.user_id,
                row.eraser,
            )
            continue
        try:
            fn(row.user_id, model_registry)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "privacy: %s's erasure by %s failed (%s: %s); tried again tomorrow",
                row.user_id,
                row.eraser,
                type(exc).__name__,
                exc,
            )
            continue
        root_delete(
            PrivacyPendingErasureModel,
            model_registry,
            where=lambda db: [db.id == row.id],
        )
        ran.setdefault(row.eraser, []).append(row.user_id)
    return ran


# -- ROOT's routes ------------------------------------------------------------


class LegalHoldRequest(ResponseModel):
    reason: str = Field(..., min_length=1, max_length=MAX_REASON)


class LegalHoldView(ResponseModel):
    user_id: str
    held: bool
    reason: Optional[str] = None
    placed_by_user_id: Optional[str] = None
    placed_at: Optional[datetime] = None
    released_by_user_id: Optional[str] = None
    released_at: Optional[datetime] = None
    release_reason: Optional[str] = None
    updated_at: Optional[datetime] = Field(
        None, description="The hold's version: a release names it in If-Match"
    )


def _view(user_id: str, hold: Optional[PrivacyLegalHoldModel]) -> LegalHoldView:
    if hold is None:
        return LegalHoldView(user_id=user_id, held=False)
    return LegalHoldView(
        user_id=user_id,
        held=hold.released_at is None,
        reason=hold.reason,
        placed_by_user_id=hold.created_by_user_id,
        placed_at=hold.created_at,
        released_by_user_id=hold.released_by_user_id,
        released_at=hold.released_at,
        release_reason=hold.release_reason,
        updated_at=hold.updated_at or hold.created_at,
    )


class LegalHoldManager(AbstractBLLManager, RouterMixin):
    """``/v1/privacy/legal-hold/{user_id}``: ROOT places, releases and reads
    legal holds; anyone else is refused."""

    prefix: ClassVar[Optional[str]] = "/v1/privacy/legal-hold"
    tags: ClassVar[Optional[List[str]]] = ["Privacy"]
    routes_to_register: ClassVar[Optional[List[Any]]] = []

    def _as_root(self) -> str:
        from zephyrex.database.StaticPermissions import is_root_id

        me = str(self.requester.id)
        if not is_root_id(me):
            raise HTTPException(status_code=403, detail="Legal holds are ROOT's alone")
        return me

    @custom_route(
        method="GET",
        path="/{user_id}",
        output_model=LegalHoldView,
        authentication_type="jwt",
        openapi_tags=("Privacy",),
        summary="Whether a user's data is under a legal hold, and the latest hold",
        expose_in=(ExposeIn.REST,),
    )
    def read_route(self, user_id: str) -> LegalHoldView:
        self._as_root()
        hold = active_hold(self.model_registry, user_id)
        if hold is None:
            past = live_rows(
                PrivacyLegalHoldModel,
                self.model_registry,
                where=lambda db: [db.user_id == user_id],
            )
            hold = max(
                past,
                key=lambda row: as_utc(row.released_at or datetime.min),
                default=None,
            )
        return _view(user_id, hold)

    @custom_route(
        method="POST",
        path="/{user_id}",
        input_model=LegalHoldRequest,
        output_model=LegalHoldView,
        authentication_type="jwt",
        openapi_tags=("Privacy",),
        summary="Hold a user's data: nothing of theirs is erased or purged",
        expose_in=(ExposeIn.REST,),
    )
    def place_route(self, user_id: str, body: LegalHoldRequest) -> LegalHoldView:
        me = self._as_root()
        return _view(user_id, place_hold(self.model_registry, user_id, body.reason, me))

    @custom_route(
        method="POST",
        path="/{user_id}/release",
        input_model=LegalHoldRequest,
        output_model=LegalHoldView,
        authentication_type="jwt",
        openapi_tags=("Privacy",),
        summary="Release a legal hold: what fell due meanwhile is erased next pass",
        expose_in=(ExposeIn.REST,),
    )
    def release_route(self, user_id: str, body: LegalHoldRequest) -> LegalHoldView:
        me = self._as_root()
        hold = active_hold(self.model_registry, user_id)
        if hold is not None:
            # An If-Match names the hold as read: a release from a stale
            # view (the hold changed or was replaced) releases nothing.
            check_route_row(hold, lambda: _view(user_id, hold).model_dump(mode="json"))
        try:
            released = release_hold(self.model_registry, user_id, body.reason, me)
        except LegalHoldReleaseUnaudited as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return _view(user_id, released)


ALL_MODELS: List[type] = [PrivacyPendingErasureModel, PrivacyLegalHoldModel]

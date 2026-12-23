# SPDX-License-Identifier: AGPL-3.0-or-later
"""SessionModel + SessionManager and the hook implementations they back.

Extracted from ``logic/BLL_Auth.py``. Core JWT issuance no longer references
the session row directly; instead it dispatches through the
``_session_hooks`` registry in ``BLL_Auth``. Importing this module (model
discovery does for every app that loads ``auth_session``) registers the
implementations it defines.

Without this extension, core JWTs are stateless — they verify on
signature/exp/aud/iss/jti/nbf but no row tracks them, so revocation, sign-
out-all-devices, and device-pairing pending-state are all unavailable.
"""

from __future__ import annotations

import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, Dict, List, Literal, Optional, Type

from zephyrex.pydantic2.sqlalchemy.indexes import TableIndex
from zephyrex.lib.DateTimeUtils import ensure_utc

from fastapi import HTTPException, Response
from sqlalchemy import select
from pydantic import Field

from zephyrex.extensions.privacy.Erasure import register_eraser
from zephyrex.extensions.privacy.Export import register_exporter
from zephyrex.logic.RootAccess import live_rows
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env
from zephyrex.pydantic2.registry import BaseModel
from zephyrex.pydantic2.fastapi import (
    AuthType,
    RouteType,
    RouterMixin,
)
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
from zephyrex.logic.BLL_Auth import (
    PendingSessionError,
    UserModel,
)

# Waits before each retry of a failed cache delete: three more tries in
# about 0.65 s, then the revocation mark alone stands for the entry.
INVALIDATION_RETRY_DELAYS_SECONDS = (0.05, 0.15, 0.45)


def _invalidate_session_cache(session_key: str | None) -> None:
    """Revoke a session's cached validity. The cache entry is deleted, with
    retries, and the revocation is marked (``mark_session_revoked``: a
    process-local mark and a signed tombstone) on every revocation, so a
    cached "valid" that survives a failed delete is still refused. Never
    raises: revocation already holds in the database."""
    if not session_key:
        return
    from zephyrex.lib.Logging import logger
    from zephyrex.logic.SessionRevocation import mark_session_revoked

    mark_session_revoked(session_key)
    from zephyrex.logic.AbstractLogicManager import (
        _cache_sync_run,
        get_entity_cache,
    )

    cache = get_entity_cache()
    if cache is None:
        return
    for attempt, delay in enumerate((0.0,) + INVALIDATION_RETRY_DELAYS_SECONDS):
        if delay:
            time.sleep(delay)
        try:
            deleted = _cache_sync_run(
                cache.invalidate("session", session_key, {"session_key": session_key})
            )
        except Exception:
            deleted = False
        # A cache that does not say (None) is taken at its word.
        if deleted is not False:
            return
        logger.info("Session cache delete failed (attempt %d)", attempt + 1)
    logger.warning(
        "Session cache delete failed after %d attempts; the revocation mark stands",
        1 + len(INVALIDATION_RETRY_DELAYS_SECONDS),
    )


class SessionModel(
    ApplicationModel.Optional,
    UpdateMixinModel.Optional,
    UserModel.Reference.Optional,
    metaclass=ModelMeta,
):
    """Persisted authentication-session row.

    Bound to a JWT via ``session_key`` (the JWT's ``jti`` claim). Verifying
    a token against this row is what makes JWTs revocable; without the
    extension the row simply does not exist and the verify path is
    stateless.
    """

    model_config = {"extra": "ignore", "populate_by_name": True}
    Manager: ClassVar[Type["SessionManager"]] = None  # type: ignore[assignment]
    # Server-side only, never in a response: the key is the JWT's jti and the
    # hash guards the refresh token. Optional because responses omit them.
    session_key: Optional[str] = Field(
        None,
        exclude=True,
        description="Unique session identifier used in JWT jti claim (write-only)",
    )
    jwt_issued_at: datetime = Field(..., description="When the JWT was issued")
    refresh_token_hash: Optional[str] = Field(
        None,
        exclude=True,
        description="Hash of refresh token if refresh mechanism is enabled (write-only)",
    )
    device_type: Optional[str] = Field(
        None,
        description="Type of device used for authentication (mobile, desktop, etc.)",
    )
    device_name: Optional[str] = Field(
        None, description="Name of the device if provided"
    )
    browser: Optional[str] = Field(
        None, description="Browser information from user agent"
    )
    is_active: bool = Field(
        True, description="Whether this session is currently active"
    )
    last_activity: datetime = Field(
        ...,
        description="Timestamp of last activity in this session",
        json_schema_extra={"bookkeeping": True},
    )
    expires_at: datetime = Field(..., description="When this session expires")
    revoked: bool = Field(
        False, description="Whether this session has been explicitly revoked"
    )
    trust_score: int = Field(50, description="Trust level of this session (0-100)")
    requires_verification: bool = Field(
        False, description="Whether additional verification is required"
    )
    grant_type: Optional[str] = Field(
        None,
        description="Identifier of the grant kind that issued this session (observability only)",
    )
    pending_state: Optional[Literal["awaiting_approval", "approved", "denied"]] = Field(
        None,
        description="Pending approval state for cross-device passwordless flows",
    )

    table_comment: ClassVar[str] = (
        "Active user authentication sessions and related metadata"
    )
    # The list reads this table serves, matched to their filter (SF Data,
    # created_at index plan); its migration builds them CONCURRENTLY.
    table_indexes: ClassVar[tuple[TableIndex, ...]] = (
        TableIndex(
            name="ix_sessions_user_created_live",
            columns=("user_id", "created_at", "id"),
            where="deleted_at IS NULL",
        ),
    )

    @classmethod
    def user_has_all_access(cls, user_id, id, db, db_manager=None, model_registry=None):
        """Allow users to delete their own sessions even if a different
        actor created them (e.g. an admin minted the row on a remote device).
        """
        if model_registry:
            Base = model_registry.DB.manager.Base
        elif db_manager:
            Base = db_manager.Base
        else:
            raise ValueError("Either model_registry or db_manager is required")
        if server_side(user_id):
            return True

        SQLAlchemy_model = cls.DB(Base)
        session_record = (
            db.query(SQLAlchemy_model).filter(SQLAlchemy_model.id == id).first()
        )
        if session_record is None:
            return False
        if hasattr(session_record, "user_id") and session_record.user_id == user_id:
            return True

        return super().user_has_all_access(user_id, id, db, db_manager)

    # M-5 — the Create schema is the public input contract. Even though
    # ``routes_to_register`` currently omits POST, schema fields are
    # reachable from any future router-config that re-enables it (and
    # from internal callers). Server-controlled state (refresh-token
    # hash, trust score, pending-state machine) is populated via
    # ``**kwargs`` from the session-management code paths and MUST NOT
    # be acceptable client input.
    class Create(BaseModel, UserModel.Reference.ID):
        session_key: str = Field(
            ..., description="Unique session identifier used in JWT jti claim"
        )
        jwt_issued_at: datetime = Field(..., description="When the JWT was issued")
        device_type: Optional[str] = Field(
            None,
            description="Type of device used for authentication (mobile, desktop, etc.)",
        )
        device_name: Optional[str] = Field(
            None, description="Name of the device if provided"
        )
        browser: Optional[str] = Field(
            None, description="Browser information from user agent"
        )
        is_active: Optional[bool] = Field(
            True, description="Whether this session is currently active"
        )
        last_activity: datetime = Field(
            ..., description="Timestamp of last activity in this session"
        )
        expires_at: datetime = Field(..., description="When this session expires")
        revoked: Optional[bool] = Field(
            False, description="Whether this session has been explicitly revoked"
        )
        requires_verification: Optional[bool] = Field(
            False, description="Whether additional verification is required"
        )
        grant_type: Optional[str] = Field(
            None,
            description="Identifier of the grant kind that issued this session",
        )

    # Defense in depth: even though the manager's ``routes_to_register``
    # restricts the public HTTP surface to LIST + GET, we keep
    # ``refresh_token_hash`` and ``trust_score`` out of the Update
    # schema. Both would be catastrophic if a future router config
    # accidentally re-exposed UPDATE — overwriting the hash with a
    # known plaintext is account takeover. The fields kept here are
    # the lifecycle bits the framework legitimately mutates from
    # session-management code paths.
    class Update(BaseModel):
        is_active: Optional[bool] = Field(None)
        last_activity: Optional[datetime] = Field(None)
        expires_at: Optional[datetime] = Field(None)
        revoked: Optional[bool] = Field(None)
        requires_verification: Optional[bool] = Field(None)
        pending_state: Optional[Literal["awaiting_approval", "approved", "denied"]] = (
            Field(None)
        )

    # No write-only field (session_key) is searchable: matches would read
    # it out (lib/WriteOnly).
    class Search(ApplicationModel.Search, UserModel.Reference.ID.Search):
        is_active: Optional[bool] = None
        revoked: Optional[bool] = None
        expires_at: Optional[DateSearchModel] = None
        device_type: Optional[StringSearchModel] = None
        browser: Optional[StringSearchModel] = None
        requires_verification: Optional[bool] = None
        trust_score: Optional[NumericalSearchModel] = None
        grant_type: Optional[StringSearchModel] = None
        pending_state: Optional[StringSearchModel] = None


class SessionManager(AbstractBLLManager, RouterMixin):
    """CRUD + admin operations on the persisted session row.

    Endpoints under ``/v1/session``:
      - ``LIST`` / ``GET`` — owner reads their own sessions.
      - ``DELETE /{id}`` — revoke a single session (``revoke_session``).
      - bulk revoke and listing helpers used by the parent ``UserManager``.
    """

    _model = SessionModel

    prefix: ClassVar[Optional[str]] = "/v1/session"
    tags: ClassVar[Optional[List[str]]] = ["User Management"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[Optional[List[RouteType]]] = [
        RouteType.LIST,
        RouteType.GET,
    ]
    auth_dependency: ClassVar[Optional[str]] = "get_user_session_manager"

    def __init__(
        self,
        requester_id: str,
        target_id: Optional[str] = None,
        target_team_id: Optional[str] = None,
        model_registry: Optional[Any] = None,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            target_id=target_id,
            target_team_id=target_team_id,
            model_registry=model_registry,
        )

    def create_validation(self, entity) -> None:
        """Refuse a duplicate ``session_key``."""
        if self.Model.DB(self.model_registry.DB.manager.Base).exists(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            session_key=entity.session_key,
        ):
            raise HTTPException(status_code=400, detail="Session key already exists")

    @custom_route(
        method="DELETE",
        path="/{id}",
        response_class=Response,
        status_code=204,
        authentication_type="jwt",
        expose_in=(ExposeIn.REST,),
        plain_error_detail=True,
        summary="Revoke session",
        description="Revokes a user session.",
    )
    def revoke_session_route(self, id: str) -> Response:
        """DELETE /v1/session/{id}: 204 and no body, as before."""
        self.revoke_session(id)
        return Response(status_code=204)

    def revoke_session(self, id: str) -> Dict[str, str]:
        # Sessions are minted by the framework as ROOT (the user is not
        # yet known when the row is materialized in the login pipeline),
        # so the row's ``created_by_user_id`` is ROOT_ID. The DB layer's
        # "system entity" rule then refuses regular-user mutations.
        # Resolve the session as ROOT, verify the caller owns it, then
        # apply the revocation as ROOT — the caller's authority is the
        # session.user_id match, not the row provenance.
        from zephyrex.database.StaticPermissions import is_root_id

        SessionDB = self.Model.DB(self.model_registry.DB.manager.Base)
        session = SessionDB.get(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=id,
            return_type="dto",
            override_dto=self.Model,
        )
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        if session.user_id != self.requester.id and not is_root_id(self.requester.id):
            raise HTTPException(
                status_code=403,
                detail="Cannot revoke another user's session",
            )
        SessionDB.update(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=id,
            new_properties={"revoked": True, "is_active": False},
        )
        _invalidate_session_cache(getattr(session, "session_key", None))
        return {"message": "Session revoked successfully"}

    def revoke_all_user_sessions(self, user_id: str) -> Dict[str, Any]:
        # Same root-write pattern as ``revoke_session``: rows are
        # ROOT-owned, so we authenticate the caller (must be the user
        # themselves or ROOT) and then mutate as ROOT.
        from zephyrex.database.StaticPermissions import is_root_id

        if user_id != self.requester.id and not is_root_id(self.requester.id):
            raise HTTPException(
                status_code=403,
                detail="Cannot revoke another user's sessions",
            )
        SessionDB = self.Model.DB(self.model_registry.DB.manager.Base)
        sessions = SessionDB.list(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            user_id=user_id,
            is_active=True,
            revoked=False,
        )
        revoked_count = 0
        for session in sessions:
            session_id = session["id"] if isinstance(session, dict) else session.id
            session_key = (
                session["session_key"]
                if isinstance(session, dict)
                else getattr(session, "session_key", None)
            )
            SessionDB.update(
                requester_id=env("ROOT_ID"),
                model_registry=self.model_registry,
                id=session_id,
                new_properties={"is_active": False, "revoked": True},
            )
            _invalidate_session_cache(session_key)
            revoked_count += 1
        return {
            "message": f"Revoked {revoked_count} sessions successfully",
            "revoked_count": revoked_count,
        }

    def update_activity(self, session_key: str) -> Dict[str, str]:
        sessions = self.Model.DB(self.model_registry.DB.manager.Base).list(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            session_key=session_key,
        )
        if not sessions:
            raise HTTPException(status_code=404, detail="Session not found")
        session = sessions[0]
        session_id = session["id"] if isinstance(session, dict) else session.id
        # The requester found it above, so it may record its use; activity is
        # bookkeeping, written without making the session a new version.
        self.Model.DB(self.model_registry.DB.manager.Base).touch(
            requester_id=env("ROOT_ID"),
            model_registry=self.model_registry,
            id=session_id,
            values={"last_activity": datetime.now(timezone.utc)},
        )
        return {"message": "Session activity updated successfully"}

    def validate_session(self, session_key: str) -> bool:
        sessions = self.Model.DB(self.model_registry.DB.manager.Base).list(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            session_key=session_key,
            is_active=True,
            revoked=False,
        )
        if not sessions:
            return False
        session = sessions[0]
        expires_at = (
            session["expires_at"] if isinstance(session, dict) else session.expires_at
        )
        expires_at = ensure_utc(expires_at)
        return expires_at > datetime.now(timezone.utc)

    def cleanup_expired_sessions(self) -> Dict[str, Any]:
        current_time = datetime.now(timezone.utc)
        expired_sessions = self.Model.DB(self.model_registry.DB.manager.Base).list(
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            filters=[
                self.Model.DB(self.model_registry.DB.manager.Base).expires_at
                < current_time,
                self.Model.DB(self.model_registry.DB.manager.Base).is_active == True,
            ],
        )
        cleaned_count = 0
        for session in expired_sessions:
            session_id = session["id"] if isinstance(session, dict) else session.id
            self.Model.DB(self.model_registry.DB.manager.Base).update(
                requester_id=self.requester.id,
                model_registry=self.model_registry,
                id=session_id,
                new_properties={"is_active": False},
            )
            cleaned_count += 1
        return {
            "message": f"Cleaned up {cleaned_count} expired sessions",
            "cleaned_count": cleaned_count,
        }

    def get_user_sessions(
        self, user_id: str, active_only: bool = True
    ) -> List[SessionModel]:
        filters: Dict[str, Any] = {"user_id": user_id}
        if active_only:
            filters.update({"is_active": True, "revoked": False})
        return self.Model.DB(self.model_registry.DB.manager.Base).list(  # type: ignore[no-any-return]
            requester_id=self.requester.id,
            model_registry=self.model_registry,
            return_type="dto",
            override_dto=SessionModel,
            **filters,
        )

    def revoke_sessions(self, user_id: str) -> int:
        return self.revoke_all_user_sessions(user_id).get("revoked_count", 0)  # type: ignore[no-any-return]


SessionModel.Manager = SessionManager


# ---------------------------------------------------------------------------
# Hook implementations registered with core BLL_Auth
# ---------------------------------------------------------------------------


def issue_session(
    *,
    user_id: str,
    model_registry: Any,
    session_key: Optional[str] = None,
    expiration_hours: int = 24,
    device_type: str = "web",
    grant_type: Optional[str] = None,
    pending_state: Optional[str] = None,
) -> str:
    """Persist a fresh ``SessionModel`` row and return its ``session_key``.

    Called by core ``UserManager.generate_jwt_token`` via the
    ``issue_session`` hook. The returned key becomes the JWT's ``jti`` claim
    so the verify path can later resolve the row and check revocation.

    A failure to persist (stale registry, ad-hoc tooling without a bound
    DB, etc.) still returns the generated key — the verify path will reject
    the token at first use because no matching row exists, which is the
    correct fail-closed behavior. The exception is logged via the framework
    logger before being swallowed.
    """
    if session_key is None:
        session_key = secrets.token_hex(16)
    if model_registry is None:
        return session_key
    now = datetime.now(timezone.utc)
    try:
        SessionModel.DB(model_registry.DB.manager.Base).create(
            requester_id=user_id,
            model_registry=model_registry,
            user_id=user_id,
            session_key=session_key,
            jwt_issued_at=now,
            device_type=device_type,
            browser="unknown",
            is_active=True,
            last_activity=now,
            expires_at=now + timedelta(hours=expiration_hours),
            revoked=False,
            trust_score=50,
            grant_type=grant_type,
            pending_state=pending_state,
        )
    except Exception:
        from zephyrex.lib.Logging import logger

        logger.exception(
            "auth_session.issue_session: failed to persist session row; "
            "token will be rejected on first verify"
        )
    return session_key


def _bound_session(session_key: str, model_registry: Any) -> Optional[tuple]:
    """The live session row a token's ``jti`` names, as ``(is_active,
    revoked, pending_state)``; None when there is no such row, more than
    one, or the read fails, which the caller refuses.

    A direct read of the three columns the check needs, not a manager
    ``get``: that read is ROOT's, so it filtered nothing but soft-deleted
    rows, and its generic path (permission filter, DTO) was 13% of an
    authenticated GET's CPU (RPG, 2026-12-23). It runs on every request a
    session cache does not answer."""
    if model_registry is None:
        return None
    try:
        sessions = SessionModel.DB(model_registry.DB.manager.Base)
        db = model_registry.DB.session()
        try:
            found = db.execute(
                select(sessions.is_active, sessions.revoked, sessions.pending_state)
                .where(
                    sessions.session_key == session_key,
                    sessions.deleted_at.is_(None),
                )
                .limit(2)
            ).all()
        finally:
            db.close()
    except Exception:
        return None
    if len(found) != 1:
        return None
    return tuple(found[0])


def enforce_not_revoked(
    payload: Dict[str, Any],
    model_registry: Any,
    db: Any = None,
) -> None:
    """Raise 401 if the JWT's bound session is missing/inactive/revoked.

    Called by core ``UserManager.verify_token`` via the
    ``enforce_not_revoked`` hook. Without this hook (extension not
    loaded), JWT verification is purely stateless — the framework still
    requires ``jti`` so that the moment ``auth_session`` does load, every
    token already in the wild becomes revocable.
    """
    session_key = payload.get("jti") if isinstance(payload, dict) else None
    if not session_key:
        raise HTTPException(
            status_code=401,
            detail="Token missing required `jti`; reauthenticate.",
        )
    if model_registry is None and db is None:
        # No DB context to consult; allow the token. Callers running
        # outside a request context (test scaffolding, CLI tooling) hit
        # this path. Production verify paths always carry a registry.
        return
    row = _bound_session(session_key, model_registry)
    if row is None:
        raise HTTPException(status_code=401, detail="Session has been revoked")
    is_active, revoked, pending_state = row
    if not is_active or revoked:
        raise HTTPException(status_code=401, detail="Session has been revoked")
    if pending_state == "awaiting_approval":
        raise PendingSessionError()


def session_manager_factory(
    *,
    requester_id: str,
    target_id: Optional[str] = None,
    target_team_id: Optional[str] = None,
    model_registry: Optional[Any] = None,
) -> SessionManager:
    """Return a ``SessionManager`` bound to the given identities.

    Called by core ``UserManager.sessions`` via the
    ``manager_factory`` hook so the parent manager can expose
    ``user.sessions`` without importing ``SessionManager`` at the core
    layer.
    """
    return SessionManager(
        requester_id=requester_id,
        target_id=target_id,
        target_team_id=target_team_id,
        model_registry=model_registry,
    )


def revoke_session_key(*, session_key: str, model_registry: Any) -> None:
    """Revoke the session a token's ``jti`` names (logout). The caller has
    already authenticated that token, which is the authority to end it;
    rows are minted as ROOT, so the update runs as ROOT (see
    ``SessionManager.revoke_session``)."""
    SessionDB = SessionModel.DB(model_registry.DB.manager.Base)
    session = SessionDB.get(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        session_key=session_key,
        return_type="dto",
        override_dto=SessionModel,
    )
    if session is None:
        return
    SessionDB.update(
        requester_id=env("ROOT_ID"),
        model_registry=model_registry,
        id=session.id,
        new_properties={"revoked": True, "is_active": False},
    )
    _invalidate_session_cache(session_key)


def renew_session(*, session_key: str, user_id: str, model_registry: Any) -> bool:
    """Record a fresh sign-in on ``user_id``'s live session ``session_key``
    (reauthentication): its ``jwt_issued_at`` becomes now. One conditional
    UPDATE, so a revoke racing it wins: a revoked, inactive, pending, expired
    or deleted session, or another user's, is not renewed. Whether it was.

    A renewal is bookkeeping, not an edit: ``updated_at`` (the row's version,
    its ETag) stays, so an If-Match the client holds still matches."""
    from sqlalchemy import update

    SessionDB = SessionModel.DB(model_registry.DB.manager.Base)
    now = datetime.now(timezone.utc)
    stamp = (
        now
        if getattr(SessionDB.expires_at.type, "timezone", False)
        else (now.replace(tzinfo=None))
    )
    with model_registry.DB.manager._get_db_session(auto_commit=False) as session:
        try:
            renewed: int = session.execute(
                update(SessionDB)
                .where(
                    SessionDB.session_key == session_key,
                    SessionDB.user_id == user_id,
                    SessionDB.revoked.is_(False),
                    SessionDB.is_active.is_(True),
                    SessionDB.pending_state.is_(None),
                    SessionDB.deleted_at.is_(None),
                    SessionDB.expires_at > stamp,
                )
                .values(
                    jwt_issued_at=stamp,
                    last_activity=stamp,
                    # Named, so the column's onupdate does not move it.
                    updated_at=SessionDB.updated_at,
                )
            ).rowcount
            session.commit()
        except Exception:
            session.rollback()
            raise
    _invalidate_session_cache(session_key)
    return renewed == 1


def revoke_user_sessions(
    *, user_id: str, requester_id: str, model_registry: Any
) -> int:
    """Revoke every active/non-revoked session for ``user_id``. Returns
    the count for observability."""
    if model_registry is None:
        return 0
    mgr = SessionManager(requester_id=requester_id, model_registry=model_registry)
    return mgr.revoke_sessions(user_id)


def erase_sessions(user_id: str, model_registry: Any) -> None:
    """A deleted account's sign-in records: each session is revoked, so a
    token it issued stops working at once, then deleted with the account
    (and so purged with it, where the app purges). Registered with the
    privacy extension's erasers; safe to run twice."""
    root_id = env("ROOT_ID")
    SessionDB = SessionModel.DB(model_registry.DB.manager.Base)
    rows: List[SessionModel] = (
        SessionDB.list(
            requester_id=root_id,
            model_registry=model_registry,
            filters=[SessionDB.user_id == user_id, SessionDB.deleted_at.is_(None)],
            return_type="dto",
            override_dto=SessionModel,
        )
        or []
    )
    for row in rows:
        SessionDB.update(
            requester_id=root_id,
            model_registry=model_registry,
            id=row.id,
            new_properties={"revoked": True, "is_active": False},
        )
        SessionDB.delete(requester_id=root_id, model_registry=model_registry, id=row.id)
        _invalidate_session_cache(row.session_key)


def export_sessions(user_id: str, model_registry: Any) -> Dict[str, Any]:
    """A user's sign-in sessions: devices, addresses, times (a session's
    key and token are write-only, so never exported)."""
    return {
        "sessions": live_rows(
            SessionModel, model_registry, where=lambda db: [db.user_id == user_id]
        )
    }


register_eraser("auth_session", erase_sessions, signs_out=True)
register_exporter("auth_session", export_sessions)


__all__ = [
    "SessionModel",
    "SessionManager",
    "issue_session",
    "enforce_not_revoked",
    "session_manager_factory",
    "revoke_user_sessions",
    "revoke_session_key",
]


# Register the hooks at module-import time. The framework's loader imports
# this module when ``auth_session`` is on ``APP_EXTENSIONS``, and any caller
# that imports a session symbol imports it too. Either path is sufficient —
# by the time any session-aware path runs, the hooks are wired. The ImportError guard
# is for the framework-bootstrap window where ``BLL_Auth`` hasn't finished
# importing yet.
def register_hooks() -> None:
    """Wire this module's implementations into core's ``_session_hooks``."""
    from zephyrex.logic.BLL_Auth import register_session_hooks

    register_session_hooks(
        issue_session=issue_session,
        enforce_not_revoked=enforce_not_revoked,
        manager_factory=session_manager_factory,
        revoke_user_sessions=revoke_user_sessions,
        revoke_session_key=revoke_session_key,
        renew_session=renew_session,
    )


try:
    register_hooks()
except ImportError:
    pass

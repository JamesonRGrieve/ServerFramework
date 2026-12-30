# SPDX-License-Identifier: AGPL-3.0-or-later
"""Admin surface for Item 56: retention's policies and legal holds.

Every rule about who may do what is in ``RetentionService``: ``admin_check``
decides who gets this far, and can never let anyone past the service's own
checks."""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field

from zephyrex.extensions.audit_retention.BLL_RetentionService import (
    LegalHoldReleaseUnaudited,
    RetentionService,
)
from zephyrex.pydantic2.fastapi import AuthType
from zephyrex.pydantic2.fastapi.resource import get_auth_dependency

MAX_REASON = 2_000


class LegalHoldReleaseRequest(BaseModel):
    """Which class's hold, and why: to place one and to release one."""

    model_config = ConfigDict(extra="forbid")

    registration_name: str = Field(..., min_length=1, max_length=200)
    reason: str = Field(..., min_length=1, max_length=MAX_REASON)


class ArchiveChangeRequest(BaseModel):
    """Why an archive is restored or deleted."""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(..., min_length=1, max_length=MAX_REASON)


def _known_sign_in() -> None:
    """Mounted on an app without the framework's middleware, nothing says how
    a request signed in: it is not server code (403)."""
    from zephyrex.logic.RequestAuth import in_request

    if not in_request():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This app cannot tell who is asking",
        )


def _default_admin_check(
    request: Request, user: Any = get_auth_dependency(AuthType.JWT)
) -> Any:
    """A signed-in requester (401 otherwise) who is ROOT or SYSTEM (403
    otherwise); a release asks for ROOT itself besides, in the service.
    ``Request`` is imported at module level: this module's annotations
    are strings, which FastAPI resolves from its globals."""
    from zephyrex.logic.AbstractLogicManager.ownership import server_side

    requester_id = getattr(user, "id", None)
    if requester_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Not signed in"
        )
    if not server_side(str(requester_id)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Audit retention is the operator's only",
        )
    return user


def create_retention_admin_router(
    *,
    retention_service: Optional[RetentionService] = None,
    retention_service_resolver: Optional[
        Callable[[], Optional[RetentionService]]
    ] = None,
    admin_check: Optional[Callable[..., Any]] = None,
    requester_resolver: Optional[Callable[..., str]] = None,
) -> APIRouter:
    """Construct the retention-admin ``APIRouter``.

    Either pass a ``retention_service`` directly, or pass a
    ``retention_service_resolver`` that returns one (lazy lookup against the
    framework's :class:`ServiceRegistry`). ``admin_check`` is a FastAPI
    dependency that must raise on unauthenticated/unauthorized callers and
    return the requester id (or any object); by default a signed-in ROOT or
    SYSTEM requester (401 unsigned, 403 anyone else). ``requester_resolver`` extracts
    a stable string id from whatever ``admin_check`` returned; if absent,
    we fall back to ``str(...)``.
    """
    if retention_service is None and retention_service_resolver is None:
        raise ValueError(
            "create_retention_admin_router requires either retention_service "
            "or retention_service_resolver"
        )

    auth_dep = admin_check or _default_admin_check

    def _resolve_service() -> RetentionService:
        svc = retention_service
        if svc is None and retention_service_resolver is not None:
            svc = retention_service_resolver()
        if svc is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="retention service not registered",
            )
        return svc

    def _resolve_requester(principal: Any) -> str:
        if requester_resolver is not None:
            try:
                return str(requester_resolver(principal))
            except Exception:  # noqa: BLE001
                pass
        if principal is None:
            return "unknown"
        for attr in ("id", "user_id", "requester_id", "username"):
            value = getattr(principal, attr, None)
            if value:
                return str(value)
        if isinstance(principal, dict):
            for key in ("id", "user_id", "requester_id", "username"):
                if principal.get(key):
                    return str(principal[key])
        return str(principal)

    router = APIRouter(tags=["retention-admin"])

    @router.get("/admin/retention/policy")
    def list_policies(principal: Any = Depends(auth_dep)) -> dict:
        policies = _resolve_service().policies(
            requester_id=_resolve_requester(principal)
        )
        return {"policies": policies, "total": len(policies)}

    @router.get("/admin/retention/archive")
    def list_archives(
        class_name: Optional[str] = Query(None, max_length=200),
        principal: Any = Depends(auth_dep),
    ) -> dict:
        found = _resolve_service().archives(
            requester_id=_resolve_requester(principal), class_name=class_name
        )
        return {"archives": found, "total": len(found)}

    @router.post("/admin/retention/archive/{archive_id}/verify")
    def verify_archive(archive_id: str, principal: Any = Depends(auth_dep)) -> dict:
        intact = _resolve_service().verify_archive(
            archive_id, requester_id=_resolve_requester(principal)
        )
        return {"id": archive_id, "intact": intact}

    @router.post("/admin/retention/archive/{archive_id}/restore")
    def restore_archive(
        archive_id: str,
        body: ArchiveChangeRequest,
        principal: Any = Depends(auth_dep),
    ) -> dict:
        service, requester_id = _resolve_service(), _resolve_requester(principal)
        _known_sign_in()
        return service.restore_archive(
            archive_id, reason=body.reason, requester_id=requester_id
        )

    @router.post("/admin/retention/archive/{archive_id}/delete")
    def delete_archive(
        archive_id: str,
        body: ArchiveChangeRequest,
        principal: Any = Depends(auth_dep),
    ) -> dict:
        service, requester_id = _resolve_service(), _resolve_requester(principal)
        _known_sign_in()
        return service.delete_archive(
            archive_id, reason=body.reason, requester_id=requester_id
        )

    @router.get("/admin/retention/legal-hold")
    def list_holds(principal: Any = Depends(auth_dep)) -> dict:
        holds = _resolve_service().legal_holds(
            requester_id=_resolve_requester(principal)
        )
        return {"holds": holds, "total": len(holds)}

    @router.post("/admin/retention/legal-hold", status_code=201)
    def place_legal_hold(
        body: LegalHoldReleaseRequest, principal: Any = Depends(auth_dep)
    ) -> dict:
        _resolve_service().place_legal_hold(
            body.registration_name,
            reason=body.reason,
            requester_id=_resolve_requester(principal),
        )
        return {"status": "held", "registration_name": body.registration_name}

    @router.post("/admin/retention/legal-hold/release")
    def release_legal_hold(
        body: LegalHoldReleaseRequest,
        principal: Any = Depends(auth_dep),
    ) -> dict:
        svc = _resolve_service()
        requester_id = _resolve_requester(principal)
        _known_sign_in()
        try:
            event_id = svc.release_legal_hold(
                body.registration_name,
                reason=body.reason,
                requester_id=requester_id,
            )
        except LegalHoldReleaseUnaudited as exc:
            # A fixed reply: the exception's text is for the log.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The release could not be audited; the legal hold stays in force",
            ) from exc
        return {
            "status": "released",
            "registration_name": body.registration_name,
            "event_id": event_id,
        }

    @router.delete("/admin/retention/legal-hold/release/{registration_name}")
    def reengage_legal_hold(
        registration_name: str,
        principal: Any = Depends(auth_dep),
    ) -> dict:
        _resolve_service().reengage_legal_hold(
            registration_name, requester_id=_resolve_requester(principal)
        )
        return {"status": "reengaged", "registration_name": registration_name}

    @router.get("/admin/retention/legal-hold/release")
    def list_released(
        principal: Any = Depends(auth_dep),
    ) -> dict:
        holds = _resolve_service().legal_holds(
            requester_id=_resolve_requester(principal)
        )
        released = [hold["class_name"] for hold in holds if not hold["held"]]
        return {"released": released, "total": len(released)}

    return router


def resolve_retention_service_from_registry(
    service_id: str,
) -> Callable[[], Optional[RetentionService]]:
    """Return a resolver that pulls the ``retention_service`` attribute off
    the :class:`ScheduledService` registered under ``service_id``.

    Pairs with :func:`make_retention_scheduled_service` which exposes the
    inner service as ``scheduled.retention_service``.
    """

    def _resolve() -> Optional[RetentionService]:
        try:
            from zephyrex.logic.AbstractService import ServiceRegistry
        except ImportError:
            return None
        scheduled = ServiceRegistry.get(service_id)
        if scheduled is None:
            return None
        return getattr(scheduled, "retention_service", None)

    return _resolve


__all__ = [
    "LegalHoldReleaseRequest",
    "create_retention_admin_router",
    "resolve_retention_service_from_registry",
]

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Audit-retention extension — retention policies, archival, legal hold."""

from typing import Any, ClassVar, Dict, List, Optional, Set

from fastapi import APIRouter, HTTPException

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    ability,
)
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import off_loop

# The cloud provider instance archives go to, and the keys that encrypt them
# (``id:base64`` of 32 bytes, comma-separated; the first encrypts). Declared
# here, not imported: the class is read before its models are.
ARCHIVE_INSTANCE_SETTING = "AUDIT_RETENTION_ARCHIVE_INSTANCE_ID"
ARCHIVE_KEYS_SETTING = "AUDIT_RETENTION_ARCHIVE_KEYS"
# The id of the ScheduledService (make_retention_scheduled_service) whose
# RetentionService the admin routes act on. Empty, the default: retention is
# not configured and no admin route is served.
RETENTION_SERVICE_ID_SETTING = "AUDIT_RETENTION_SERVICE_ID"


class EXT_AuditRetention(AbstractStaticExtension):
    """Retention policy management, archival, and legal-hold workflows.

    Audit-log retention is a compliance/operational concern. Generic
    deployments do not need legal hold or jurisdictional retention
    windows; this extension is the opt-in path for them.
    """

    name: ClassVar[str] = "audit_retention"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "Retention policies, archival to a deployment's object storage, "
        "and legal-hold workflows for the framework's audit log"
    )

    _env: ClassVar[Dict[str, Any]] = {
        RETENTION_SERVICE_ID_SETTING: "",
        ARCHIVE_INSTANCE_SETTING: "",
        ARCHIVE_KEYS_SETTING: "",
    }
    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="cloud",
                friendly_name="Cloud storage",
                optional=True,
                reason="Where rows are archived before they are deleted",
            )
        ]
    )
    # The operator's (ROOT and SYSTEM), and never an agent's.
    _abilities: ClassVar[Set[str]] = {
        "retention_policy",
        "legal_hold",
        "retention_archive",
    }
    _providers: ClassVar[List] = []

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing audit_retention extension")
        return True

    @classmethod
    def _service_id(cls) -> str:
        return str(cls.get_env_value(RETENTION_SERVICE_ID_SETTING) or "").strip()

    @classmethod
    def _service(cls) -> Any:
        """The app's retention service; 503 when none is registered."""
        from zephyrex.extensions.audit_retention.EP_Retention_Admin import (
            resolve_retention_service_from_registry,
        )

        service_id = cls._service_id()
        service = (
            resolve_retention_service_from_registry(service_id)()
            if service_id
            else None
        )
        if service is None:
            raise HTTPException(
                status_code=503, detail="retention service not registered"
            )
        return service

    @classmethod
    @ability("retention_policy", agent_invocable=False)
    @off_loop
    def retention_policy(cls, requester_id: str) -> List[Dict[str, Any]]:
        """Each audit class: how long its rows are kept, whether they are
        archived before they are deleted, and whether it is held."""
        policies: List[Dict[str, Any]] = cls._service().policies(
            requester_id=requester_id
        )
        return policies

    @classmethod
    @ability("legal_hold", agent_invocable=False)
    @off_loop
    def legal_hold(
        cls,
        requester_id: str,
        action: str = "status",
        class_name: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """``status``, or ``place`` or ``release`` a hold on ``class_name``
        for ``reason``; the holds afterwards. Releasing is ROOT's alone."""
        from zephyrex.extensions.audit_retention.EP_Retention_Admin import MAX_REASON

        service = cls._service()
        if action not in ("status", "place", "release"):
            raise HTTPException(
                status_code=422, detail="action is status, place or release"
            )
        if action != "status":
            if not class_name or not reason or len(reason) > MAX_REASON:
                raise HTTPException(
                    status_code=422,
                    detail=f"{action} needs a class_name and a reason of at "
                    f"most {MAX_REASON} characters",
                )
            change = (
                service.place_legal_hold
                if action == "place"
                else service.release_legal_hold
            )
            change(class_name, reason=reason, requester_id=requester_id)
        holds: List[Dict[str, Any]] = service.legal_holds(requester_id=requester_id)
        return holds

    @classmethod
    @ability("retention_archive", agent_invocable=False)
    @off_loop
    def retention_archive(
        cls,
        requester_id: str,
        action: str = "status",
        class_name: Optional[str] = None,
        archive_id: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """``status``: the newest archived files, of ``class_name`` if named.
        ``verify``: whether ``archive_id``'s file is still what was stored.
        ``restore`` or ``delete`` it, for ``reason``: ROOT's alone."""
        from zephyrex.extensions.audit_retention.EP_Retention_Admin import MAX_REASON

        service = cls._service()
        if action == "status":
            return {
                "archives": service.archives(
                    requester_id=requester_id, class_name=class_name
                )
            }
        if action not in ("verify", "restore", "delete") or not archive_id:
            raise HTTPException(
                status_code=422,
                detail="action is status, or verify, restore or delete with an "
                "archive_id",
            )
        if action != "verify":
            if not reason or len(reason) > MAX_REASON:
                raise HTTPException(
                    status_code=422,
                    detail=f"{action} needs a reason of at most {MAX_REASON} "
                    "characters",
                )
            change = (
                service.restore_archive
                if action == "restore"
                else service.delete_archive
            )
            changed: Dict[str, Any] = change(
                archive_id, reason=reason, requester_id=requester_id
            )
            return changed
        return {
            "id": archive_id,
            "intact": service.verify_archive(archive_id, requester_id=requester_id),
        }

    @classmethod
    def routers(cls, model_registry: Any) -> List[APIRouter]:
        """The retention admin routes, served to ROOT and SYSTEM only, and
        only when ``AUDIT_RETENTION_SERVICE_ID`` names the retention service.
        They answer 503 until that service is registered."""
        service_id = cls._service_id()
        if not service_id:
            return []
        from zephyrex.extensions.audit_retention.EP_Retention_Admin import (
            create_retention_admin_router,
            resolve_retention_service_from_registry,
        )

        return [
            create_retention_admin_router(
                retention_service_resolver=resolve_retention_service_from_registry(
                    service_id
                )
            )
        ]

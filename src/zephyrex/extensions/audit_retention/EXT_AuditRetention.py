# SPDX-License-Identifier: AGPL-3.0-or-later
"""Audit-retention extension — retention policies, archival, legal hold."""

from typing import Any, ClassVar, Dict, List, Set

from fastapi import APIRouter

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Logging import logger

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

    _env: ClassVar[Dict[str, Any]] = {RETENTION_SERVICE_ID_SETTING: ""}
    # None: retention runs as the scheduled RetentionService and the admin
    # endpoints, not as abilities (the unimplemented ones were removed, as
    # backup_restore's were, #25).
    _abilities: ClassVar[Set[str]] = set()
    _providers: ClassVar[List] = []

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing audit_retention extension")
        return True

    @classmethod
    def routers(cls, model_registry: Any) -> List[APIRouter]:
        """The legal-hold admin routes, served to ROOT and SYSTEM only, and
        only when ``AUDIT_RETENTION_SERVICE_ID`` names the retention service.
        They answer 503 until that service is registered."""
        service_id = str(cls.get_env_value(RETENTION_SERVICE_ID_SETTING) or "").strip()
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

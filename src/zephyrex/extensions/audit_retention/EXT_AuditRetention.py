# SPDX-License-Identifier: AGPL-3.0-or-later
"""Audit-retention extension — retention policies, archival, legal hold."""

from typing import Any, ClassVar, Dict, List, Set

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Logging import logger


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

    _env: ClassVar[Dict[str, Any]] = {}
    # None: retention runs as the scheduled RetentionService and the admin
    # endpoints, not as abilities (the unimplemented ones were removed, as
    # backup_restore's were, #25).
    _abilities: ClassVar[Set[str]] = set()
    _providers: ClassVar[List] = []

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing audit_retention extension")
        return True

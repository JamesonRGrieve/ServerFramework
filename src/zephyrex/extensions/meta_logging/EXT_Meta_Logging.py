# SPDX-License-Identifier: AGPL-3.0-or-later
"""meta_logging extension definition.

Contributes the ``audit_logs`` and ``system_logs`` tables and their managers
(``BLL_Meta_Logging``), and records in the audit log what the app's users
change and every sign-in (``BLL_Audit_Flows``). Where the app has InfluxDB set
up, a service moves the audit log there (``InfluxAuditStore``). The
hooks are bound when those modules are imported, and act only in apps that
loaded this extension.
"""

from typing import Any, ClassVar, Dict, List

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Dependencies import Dependencies, EXT_Dependency, PIP_Dependency


class EXT_Meta_Logging(AbstractStaticExtension):
    name: ClassVar[str] = "meta_logging"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "Durable audit and system log records"

    dependencies: ClassVar[Dependencies] = Dependencies(
        [
            EXT_Dependency(
                name="database",
                friendly_name="Database Connectivity",
                optional=True,
                reason="Keeps the audit log in InfluxDB, where one is set up",
            ),
            PIP_Dependency(
                name="influxdb-client",
                friendly_name="InfluxDB 2.x Python Library",
                optional=True,
                semver=">=1.36.0",
                reason="Writes the audit log to InfluxDB",
            ),
        ]
    )

    _env: ClassVar[Dict[str, Any]] = {
        # "false" stops recording each created, updated or deleted record;
        # sign-ins and entries written by name are still recorded.
        "AUDIT_LOG_CHANGES": "true",
    }

    @classmethod
    def register_services(cls, model_registry: Any, requester_id: str) -> List[Any]:
        """The worker that sends audit entries to InfluxDB. It does nothing
        while the app has none set up, so setting one up needs no restart."""
        from zephyrex.extensions.meta_logging.SVC_AuditShipping import (
            AuditShippingService,
        )

        return [
            AuditShippingService(
                requester_id=requester_id, model_registry=model_registry
            )
        ]

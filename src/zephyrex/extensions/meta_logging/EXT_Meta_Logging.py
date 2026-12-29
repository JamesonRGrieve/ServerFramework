# SPDX-License-Identifier: AGPL-3.0-or-later
"""meta_logging extension definition.

Contributes the ``audit_logs`` and ``system_logs`` tables and their managers
(``BLL_Meta_Logging``), and records in the audit log what the app's users
change and every sign-in (``BLL_Audit_Flows``). It has no lifecycle work: the
hooks are bound when those modules are imported, and act only in apps that
loaded this extension.
"""

from typing import Any, ClassVar, Dict

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension


class EXT_Meta_Logging(AbstractStaticExtension):
    name: ClassVar[str] = "meta_logging"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "Durable audit and system log records"

    _env: ClassVar[Dict[str, Any]] = {
        # "false" stops recording each created, updated or deleted record;
        # sign-ins and entries written by name are still recorded.
        "AUDIT_LOG_CHANGES": "true",
    }

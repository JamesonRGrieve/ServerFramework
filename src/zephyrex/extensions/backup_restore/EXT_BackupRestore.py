# SPDX-License-Identifier: AGPL-3.0-or-later
"""Backup-restore extension — backup commands, targets, restore drills."""

from typing import Any, ClassVar, Dict, List, Set

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension
from zephyrex.lib.Logging import logger


class EXT_BackupRestore(AbstractStaticExtension):
    """Backup commands, a local archival target, restore drills.

    Backup is operational, not framework-primitive. Storage choice and
    RTO/RPO are deployment-specific. The framework keeps the pure
    primitives (database session management) in core; backup belongs
    in an extension that deployments opt into.
    """

    name: ClassVar[str] = "backup_restore"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = (
        "Backup commands (sqlite3 / pg_dump), a local archival target, "
        "and the restore-drill runner"
    )

    _env: ClassVar[Dict[str, Any]] = {}
    # None: backups are run by the service and the drill runner, not as
    # abilities (the operator removed the unimplemented ones, #25).
    _abilities: ClassVar[Set[str]] = set()
    _providers: ClassVar[List] = []

    @classmethod
    def on_initialize(cls) -> bool:
        logger.debug("Initializing backup_restore extension")
        return True

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Archives kept in one process, for tests of the service alone. A deployment
uses ``BLL_RetentionArchive.CloudArchives`` (the default)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from zephyrex.extensions.audit_retention.BLL_RetentionArchive import (
    Archive,
    ArchiveDeleted,
)


class MemoryArchives:
    """``before`` runs at each store: to fail it, or to act during one."""

    def __init__(self, before: Optional[Callable[[], None]] = None) -> None:
        self.files: List[List[Dict[str, Any]]] = []
        self.records: List[Archive] = []
        self.deleted: Set[str] = set()
        self._before = before

    @property
    def rows(self) -> List[Dict[str, Any]]:
        return [row for file in self.files for row in file]

    def store(self, class_name: str, rows: Sequence[Dict[str, Any]]) -> Archive:
        if self._before is not None:
            self._before()
        self.files.append(list(rows))
        archive = Archive(
            id=str(uuid.uuid4()),
            class_name=class_name,
            provider_instance_id="memory",
            path=f"memory/{len(self.files)}",
            sha256="0" * 64,
            size=0,
            row_count=len(rows),
            key_id="none",
            created_at=datetime.now(timezone.utc),
        )
        self.records.append(archive)
        return archive

    def listed(self, class_name: Optional[str], limit: int) -> List[Archive]:
        found = [a for a in self.records if class_name in (None, a.class_name)]
        return found[::-1][:limit]

    def verify(self, archive_id: str) -> Optional[bool]:
        return True if self.read(archive_id) else None

    def read(self, archive_id: str) -> Optional[Tuple[Archive, List[Dict[str, Any]]]]:
        if archive_id in self.deleted:
            raise ArchiveDeleted("it was deleted")
        for archive in self.records:
            if archive.id == archive_id:
                file = self.files[int(archive.path.rpartition("/")[2]) - 1]
                return archive, list(file)
        return None

    def delete(self, archive: Archive, reason: str, by: str) -> None:
        if self._before is not None:
            self._before()
        self.records.remove(archive)
        self.deleted.add(archive.id)

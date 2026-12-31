# SPDX-License-Identifier: AGPL-3.0-or-later
"""Holds kept in one process, for tests of the service alone. A deployment
uses ``BLL_RetentionHolds.DatabaseHolds`` (the default): these are neither
shared between workers nor kept over a restart."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import Dict, FrozenSet, Iterator, List, Set, Tuple

from zephyrex.extensions.audit_retention.BLL_RetentionHolds import (
    Hold,
    InPlace,
    held_already,
    not_held,
)


class MemoryHolds:
    def __init__(self) -> None:
        self.rows: List[Hold] = []
        self.users: FrozenSet[str] = frozenset()

    def _held(self, class_name: str) -> bool:
        return any(h.class_name == class_name and h.in_place for h in self.rows)

    def latest(self) -> Dict[str, Hold]:
        latest: Dict[str, Hold] = {}
        for hold in self.rows:
            known = latest.get(hold.class_name)
            if known is None or hold.in_place or not known.in_place:
                latest[hold.class_name] = hold
        return latest

    def declared(self) -> Set[Tuple[str, str]]:
        return {
            (hold.class_name, hold.code_reason)
            for hold in self.rows
            if hold.code_reason is not None
        }

    def place(self, class_name: str, reason: str, by: str) -> Hold:
        if self._held(class_name):
            raise held_already(class_name)
        hold = Hold(class_name, reason, by, datetime.now(timezone.utc))
        self.rows.append(hold)
        return hold

    def record_declared(self, class_name: str, reason: str) -> bool:
        if any(
            h.class_name == class_name and h.code_reason == reason for h in self.rows
        ):
            return False
        now = datetime.now(timezone.utc)
        self.rows.append(Hold(class_name, reason, "root", now, code_reason=reason))
        return True

    def release(self, class_name: str, reason: str, by: str) -> None:
        if not self._held(class_name):
            raise not_held(class_name)
        self.rows = [
            (
                replace(
                    hold,
                    released_at=datetime.now(timezone.utc),
                    released_by=by,
                    release_reason=reason,
                )
                if hold.class_name == class_name and hold.in_place
                else hold
            )
            for hold in self.rows
        ]

    @contextmanager
    def deleting(self) -> Iterator[InPlace]:
        yield frozenset(h.class_name for h in self.rows if h.in_place), self.users

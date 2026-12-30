# SPDX-License-Identifier: AGPL-3.0-or-later
"""What everything that deletes for good asks about legal holds.

``privacy`` holds everything of one user; ``audit_retention`` holds a whole
class of audit rows. Either may be loaded without the other, so what they
share is here:

- :func:`lock_holds`, the one lock that placing a hold and deleting take;
- :func:`held_users`, the users under a hold (none without ``privacy``).
"""

from __future__ import annotations

from typing import Any, FrozenSet

from sqlalchemy import text
from sqlalchemy.orm import Session

from zephyrex.lib.ExtensionSlot import ExtensionSlot

# The advisory lock on PostgreSQL ("privacy!" as eight bytes).
HOLDS_LOCK_KEY = 0x7072697661637921

# (registry) -> the users a hold is in place on. Filled by ``privacy``.
held_users_slot: ExtensionSlot[[Any], FrozenSet[str]] = ExtensionSlot(
    "privacy.held_users"
)


def held_users(model_registry: Any) -> FrozenSet[str]:
    """The users a legal hold is in place on. What the read raises
    propagates: a caller that cannot tell deletes nothing."""
    return held_users_slot.call_or(frozenset(), model_registry)


def lock_holds(session: Session) -> None:
    """Serialize ``session``'s transaction, until it ends, with every other
    that places a legal hold or runs a purge pass: a hold is then either
    seen by a pass or placed only once the pass has committed.

    PostgreSQL: a transaction-scoped advisory lock on one fixed key.
    SQLite: its single write lock, taken up front by ``BEGIN IMMEDIATE``
    (pysqlite begins no transaction of its own before a write; inside one
    already open, as a test's rollback scope, the first write takes it).
    Other databases take no lock: the re-check before each pass commits
    still catches a hold placed earlier in the pass."""
    connection = session.connection()
    name = connection.dialect.name
    if name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": HOLDS_LOCK_KEY}
        )
    elif name == "sqlite":
        raw = connection.connection.dbapi_connection
        if raw is not None and not getattr(raw, "in_transaction", True):
            connection.exec_driver_sql("BEGIN IMMEDIATE")

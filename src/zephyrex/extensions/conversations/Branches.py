# SPDX-License-Identifier: AGPL-3.0-or-later
"""Which messages a branch of a conversation shows.

A conversation is one line of messages until someone has an answer written
again or rewrites a message: then a branch leaves the line after some message
(``after_message_id``; none: before the first). A branch shows its own
messages and, up to that one, what the branch it left shows. A message is in
one branch, or in none: the line the conversation began with. Nothing is
copied or moved, so the older version stays as it was.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional

from sqlalchemy import and_, or_

# The branch the conversation is on now, where None is the first line.
CURRENT: Any = object()


def up_to(table: Any, created_at: Any, message_id: str, *, itself: bool) -> Any:
    """The messages before one, in the order they are read, and ``itself``."""
    earlier_id = table.id <= message_id if itself else table.id < message_id
    return or_(
        table.created_at < created_at,
        and_(table.created_at == created_at, earlier_id),
    )


def shown_in(table: Any, branches: Mapping[str, Any], branch_id: Optional[str]) -> Any:
    """The filter for the messages ``branch_id`` shows, of a conversation
    whose branches are ``branches`` by id."""
    parts: List[Any] = []
    limit: List[Any] = []
    while branch_id is not None:
        branch = branches[branch_id]
        parts.append(and_(table.branch_id == branch_id, *limit))
        if branch.after_message_id is None:
            return or_(*parts)
        limit = [
            up_to(table, branch.after_created_at, branch.after_message_id, itself=True)
        ]
        # The branch the shared message is itself in, so its own limit is
        # never past the one it left at.
        branch_id = branch.parent_id
    parts.append(and_(table.branch_id.is_(None), *limit))
    return or_(*parts)

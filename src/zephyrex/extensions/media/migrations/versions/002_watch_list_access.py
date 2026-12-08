# SPDX-License-Identifier: AGPL-3.0-or-later
"""Watch-lists' access follows the list: its members, titles and wants
reference it by the framework's names (``watch_list_id``,
``watch_list_title_id``), so they inherit access from it, and each live
member of a live list is granted view and edit on it (a ``permissions``
row, acl_rbac), as the code now grants a member it adds.

Upgrade renames ``watch_list_members.list_id`` and
``watch_list_titles.list_id`` to ``watch_list_id`` and
``watch_list_wants.title_id`` to ``watch_list_title_id`` (their indexes
with them), then writes the members' grants; a member already granted is
not granted twice.

Downgrade removes every grant on a watch-list (the code before this one
reads membership rows and no grants, and any grant made since would
outlive it) and renames the columns back.
"""

import uuid
from datetime import datetime, timezone
from typing import List, Sequence, Tuple, Union

import sqlalchemy as sa
from alembic import op

from zephyrex.lib.Environment import env

revision: str = "002_media_watch_list_access"
down_revision: Union[str, None] = "001_media_watch_lists"
branch_labels: Union[str, Sequence[str], None] = None
# acl_rbac's ``permissions`` is migrated first: media declares acl_rbac as a
# dependency (MigrationOrdering), as no extension's revisions name another's.
depends_on: Union[str, Sequence[str], None] = None

RESOURCE_TYPE = "watch_lists"

# (table, column before, column after)
RENAMES: List[Tuple[str, str, str]] = [
    ("watch_list_members", "list_id", "watch_list_id"),
    ("watch_list_titles", "list_id", "watch_list_id"),
    ("watch_list_wants", "title_id", "watch_list_title_id"),
]


def _indexes(table: str) -> set:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _rename(table: str, before: str, after: str) -> None:
    if f"ix_{table}_{before}" in _indexes(table):
        op.drop_index(f"ix_{table}_{before}", table_name=table)
    with op.batch_alter_table(table) as batch:
        batch.alter_column(before, new_column_name=after)
    if f"ix_{table}_{after}" not in _indexes(table):
        op.create_index(f"ix_{table}_{after}", table, [after])


def _grant_members() -> int:
    """A view-and-edit grant for each live member of a live list that has
    none; how many were written."""
    bind = op.get_bind()
    members = bind.execute(
        sa.text(
            "SELECT DISTINCT m.watch_list_id, m.user_id"
            " FROM watch_list_members m JOIN watch_lists w ON w.id = m.watch_list_id"
            " WHERE m.deleted_at IS NULL AND w.deleted_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM permissions p"
            "  WHERE p.resource_type = :resource_type"
            "  AND p.resource_id = m.watch_list_id AND p.user_id = m.user_id"
            "  AND p.deleted_at IS NULL)"
        ),
        {"resource_type": RESOURCE_TYPE},
    ).fetchall()
    if not members:
        return 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    root = env("ROOT_ID")
    permissions = sa.table(
        "permissions",
        *(
            sa.column(name)
            for name in (
                "id",
                "resource_type",
                "resource_id",
                "user_id",
                "can_view",
                "can_execute",
                "can_copy",
                "can_edit",
                "can_delete",
                "can_share",
                "enabled",
                "created_at",
                "created_by_user_id",
            )
        ),
    )
    op.bulk_insert(
        permissions,
        [
            {
                "id": str(uuid.uuid4()),
                "resource_type": RESOURCE_TYPE,
                "resource_id": list_id,
                "user_id": user_id,
                "can_view": True,
                "can_execute": False,
                "can_copy": False,
                "can_edit": True,
                "can_delete": False,
                "can_share": False,
                "enabled": True,
                "created_at": now,
                "created_by_user_id": root,
            }
            for list_id, user_id in members
        ],
    )
    return len(members)


def upgrade() -> None:
    for table, before, after in RENAMES:
        _rename(table, before, after)
    _grant_members()


def downgrade() -> None:
    op.get_bind().execute(
        sa.text("DELETE FROM permissions WHERE resource_type = :resource_type"),
        {"resource_type": RESOURCE_TYPE},
    )
    for table, before, after in reversed(RENAMES):
        _rename(table, after, before)

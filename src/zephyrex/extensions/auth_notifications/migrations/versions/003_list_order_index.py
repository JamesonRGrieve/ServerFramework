# SPDX-License-Identifier: AGPL-3.0-or-later
"""A user's notification inbox in order: (user_id, created_at, id).

Built CONCURRENTLY on PostgreSQL (no write lock on a large table) and partial
on ``deleted_at IS NULL`` where the database supports it; the model declares
the same indexes (``table_indexes``). See ``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

revision: str = "003_auth_notifications_list_order_index"
down_revision: Union[str, None] = "002_auth_notifications_notification_reference"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(
        "ix_user_notifications_user_created_live",
        "user_notifications",
        ["user_id", "created_at", "id"],
        where="deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index("ix_user_notifications_user_created_live", "user_notifications")

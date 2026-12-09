# SPDX-License-Identifier: AGPL-3.0-or-later
"""A conversation's messages in order: (conversation_id, created_at, id).

Built CONCURRENTLY on PostgreSQL (no write lock on a large table) and partial
on ``deleted_at IS NULL`` where the database supports it; the model declares
the same indexes (``table_indexes``). See ``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

revision: str = "002_conversations_list_order_index"
down_revision: Union[str, None] = "8e3e620b8509"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(
        "ix_messages_conversation_created_live",
        "messages",
        ["conversation_id", "created_at", "id"],
        where="deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index("ix_messages_conversation_created_live", "messages")

# SPDX-License-Identifier: AGPL-3.0-or-later
"""The audit and system logs in order, unfiltered (the admin views): (created_at, id).

Built CONCURRENTLY on PostgreSQL (no write lock on a large table) and partial
on ``deleted_at IS NULL`` where the database supports it; the model declares
the same indexes (``table_indexes``). See ``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

revision: str = "003_meta_logging_list_order_index"
down_revision: Union[str, None] = "002_meta_logging_tables"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(
        "ix_audit_logs_created_live",
        "audit_logs",
        ["created_at", "id"],
        where="deleted_at IS NULL",
    )
    create_index(
        "ix_system_logs_created_live",
        "system_logs",
        ["created_at", "id"],
        where="deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index("ix_system_logs_created_live", "system_logs")
    drop_index("ix_audit_logs_created_live", "audit_logs")

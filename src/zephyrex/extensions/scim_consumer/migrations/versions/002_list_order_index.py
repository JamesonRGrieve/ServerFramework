# SPDX-License-Identifier: AGPL-3.0-or-later
"""A SCIM connection's provisioning log in order: (scim_connection_id, created_at, id).

Built CONCURRENTLY on PostgreSQL (no write lock on a large table) and partial
on ``deleted_at IS NULL`` where the database supports it; the model declares
the same indexes (``table_indexes``). See ``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

revision: str = "002_scim_consumer_list_order_index"
down_revision: Union[str, None] = "001_scim_consumer_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(
        "ix_scim_provisioning_logs_connection_created_live",
        "scim_provisioning_logs",
        ["scim_connection_id", "created_at", "id"],
        where="deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index(
        "ix_scim_provisioning_logs_connection_created_live", "scim_provisioning_logs"
    )

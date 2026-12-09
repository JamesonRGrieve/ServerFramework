# SPDX-License-Identifier: AGPL-3.0-or-later
"""Webhook deliveries: a subscription's history in order, (webhook_subscription_id,
created_at, id); and the worker's due poll, (next_attempt_at) WHERE status =
'pending' AND deleted_at IS NULL, which replaces 001's (status, next_attempt_at):
smaller, and exactly the poll's predicate. The downgrade puts 001's back.

Built CONCURRENTLY on PostgreSQL (no write lock on a large table) and partial
on ``deleted_at IS NULL`` where the database supports it; the model declares
the same indexes (``table_indexes``). See ``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

TABLE = "webhook_deliveries"
HISTORY = "ix_webhook_deliveries_subscription_created_live"
DUE = "ix_webhook_deliveries_pending_due"
OLD_DUE = "ix_webhook_deliveries_due"
# The stored value of BLL_WebhookDelivery.PENDING, exactly.
DUE_WHERE = "status = 'pending' AND deleted_at IS NULL"

revision: str = "002_webhooks_list_order_and_due_index"
down_revision: Union[str, None] = "001_webhooks_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(
        HISTORY,
        TABLE,
        ["webhook_subscription_id", "created_at", "id"],
        where="deleted_at IS NULL",
    )
    # The new due index first, so the poll is never without one.
    create_index(DUE, TABLE, ["next_attempt_at"], where=DUE_WHERE)
    drop_index(OLD_DUE, TABLE)


def downgrade() -> None:
    create_index(OLD_DUE, TABLE, ["status", "next_attempt_at"])
    drop_index(DUE, TABLE)
    drop_index(HISTORY, TABLE)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""The turns running now, by the message they answer: read each time someone
opens a conversation, however many finished turns there are.

Built CONCURRENTLY on PostgreSQL; the model declares the same index
(``table_indexes``). See ``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

revision: str = "007_ai_agents_running_turns"
down_revision: Union[str, None] = "006_ai_agents_provider_off"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX, TABLE = "ix_invocation_instances_running", "invocation_instances"


def upgrade() -> None:
    create_index(
        INDEX,
        TABLE,
        ["trigger_message_id"],
        where="status = 'running' AND deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index(INDEX, TABLE)

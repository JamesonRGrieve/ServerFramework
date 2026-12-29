# SPDX-License-Identifier: AGPL-3.0-or-later
"""``conversation_shares``: read-only links to conversations."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "004_conversations_shares"
down_revision: Union[str, None] = "003_conversations_imported_messages"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "conversation_shares"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column(
            "user_id",
            sa.String(),
            sa.ForeignKey("users.id"),
            nullable=False,
            comment="The ID of the related user",
        ),
        sa.Column(
            "conversation_id",
            sa.String(),
            sa.ForeignKey("conversations.id"),
            nullable=False,
            comment="The ID of the related conversation",
        ),
        sa.Column(
            "token_hash",
            sa.String(),
            nullable=True,
            comment="SHA-256 digest of the share's token",
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(),
            nullable=True,
            comment="When the share ends; none: when it is deleted",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Read-only links to conversations",
        info={"extension": "conversations"},
    )
    op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])
    op.create_index(f"ix_{TABLE}_token_hash", TABLE, ["token_hash"], unique=True)


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_token_hash", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

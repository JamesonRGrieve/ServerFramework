# SPDX-License-Identifier: AGPL-3.0-or-later
"""``conversation_branches``, and ``branch_id`` on messages, conversations and
shares. What there is already stays in no branch: the line each conversation
began with. ``branch_id`` has no foreign key: a conversation names a branch
and a branch its conversation, and neither could be made first."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "006_conversations_branches"
down_revision: Union[str, None] = "005_conversations_favourite"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "conversation_branches"
COLUMNS = (
    ("messages", "The branch the message is in; none: the first line"),
    ("conversations", "The branch it is on now; none: the first line"),
    ("conversation_shares", "The branch it shares; none: the first line"),
)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column(
                "conversation_id",
                sa.String(),
                sa.ForeignKey("conversations.id"),
                nullable=False,
                comment="The ID of the related conversation",
            ),
            sa.Column(
                "parent_id",
                sa.String(),
                sa.ForeignKey(f"{TABLE}.id"),
                nullable=True,
                comment="The branch it left; none: the first line",
            ),
            sa.Column(
                "after_message_id",
                sa.String(),
                nullable=True,
                comment="The last message shared with it; none: it shares none",
            ),
            sa.Column(
                "after_created_at",
                sa.DateTime(),
                nullable=True,
                comment="When that message was posted",
            ),
            sa.Column("id", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("created_by_user_id", sa.String(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.Column("updated_by_user_id", sa.String(), nullable=True),
            sa.Column("deleted_by_user_id", sa.String(), nullable=True),
            sa.Column("deleted_at", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            comment="Where a conversation goes on in another way after a message",
            info={"extension": "conversations"},
        )
        op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])
    for table, comment in COLUMNS:
        if "branch_id" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(
                table,
                sa.Column("branch_id", sa.String(), nullable=True, comment=comment),
            )


def downgrade() -> None:
    for table, _ in reversed(COLUMNS):
        op.drop_column(table, "branch_id")
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""``answer_choices``: which of two answers to a message was better."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "007_conversations_choices"
down_revision: Union[str, None] = "006_conversations_branches"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "answer_choices"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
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
            "user_id",
            sa.String(),
            sa.ForeignKey("users.id"),
            nullable=True,
            comment="The ID of the related user",
        ),
        sa.Column(
            "message_id",
            sa.String(),
            nullable=False,
            comment="The message both answers are to",
        ),
        sa.Column(
            "branch_id",
            sa.String(),
            nullable=True,
            comment="The branch of the better answer; none: the first line",
        ),
        sa.Column(
            "other_branch_id",
            sa.String(),
            nullable=True,
            comment="The branch of the other answer; none: the first line",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Which of two answers to a message was better",
        info={"extension": "conversations"},
    )
    op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

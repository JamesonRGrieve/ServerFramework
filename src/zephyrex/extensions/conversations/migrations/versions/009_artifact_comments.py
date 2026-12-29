# SPDX-License-Identifier: AGPL-3.0-or-later
"""``artifact_comments``: comments on a section of a conversation's file."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "009_conversations_comments"
down_revision: Union[str, None] = "008_conversations_versions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "artifact_comments"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column(
            "artifact_id",
            sa.String(),
            sa.ForeignKey("artifacts.id"),
            nullable=False,
            comment="The ID of the related artifact",
        ),
        sa.Column(
            "user_id",
            sa.String(),
            sa.ForeignKey("users.id"),
            nullable=True,
            comment="The ID of the related user",
        ),
        sa.Column(
            "content", sa.String(), nullable=False, comment="What the comment says"
        ),
        sa.Column(
            "number",
            sa.Integer(),
            nullable=False,
            comment="The version of the file it is about",
        ),
        sa.Column(
            "first_line",
            sa.Integer(),
            nullable=False,
            comment="The section's first line, from 1",
        ),
        sa.Column(
            "last_line",
            sa.Integer(),
            nullable=False,
            comment="The section's last line",
        ),
        sa.Column(
            "resolved",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="Whether it is dealt with",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Comments on a section of a conversation's file",
        info={"extension": "conversations"},
    )
    op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

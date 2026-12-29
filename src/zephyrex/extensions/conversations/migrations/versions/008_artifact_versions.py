# SPDX-License-Identifier: AGPL-3.0-or-later
"""``artifact_versions``: every content a conversation's file has had. A file
there is keeps its present content as version 1 when it is next changed."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "008_conversations_versions"
down_revision: Union[str, None] = "007_conversations_choices"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "artifact_versions"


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
            "number",
            sa.Integer(),
            nullable=False,
            comment="Which version it is, from 1",
        ),
        sa.Column(
            "content",
            sa.String(),
            nullable=False,
            comment="The file's content in this version",
        ),
        sa.Column(
            "encrypted",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
            comment="Whether the content is encrypted",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Every content a conversation's file has had",
        info={"extension": "conversations"},
    )
    op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

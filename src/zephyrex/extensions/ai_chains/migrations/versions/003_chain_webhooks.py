# SPDX-License-Identifier: AGPL-3.0-or-later
"""``chain_webhooks``: a chain or a prompt started by a signed call.

``prompt_id`` carries no foreign key constraint, as on a step: the
ai_prompts extension's migrations run on their own.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_ai_chains_webhooks"
down_revision: Union[str, None] = "002_ai_chains_list_order_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "chain_webhooks"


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
            "chain_id",
            sa.String(),
            sa.ForeignKey("chains.id"),
            nullable=True,
            comment="The ID of the related chain",
        ),
        sa.Column(
            "prompt_id",
            sa.String(),
            nullable=True,
            comment="The ID of the related prompt",
        ),
        sa.Column(
            "name",
            sa.String(),
            nullable=True,
            comment="What calls it, for its owner",
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            comment="Whether its calls start anything",
        ),
        sa.Column(
            "secret",
            sa.String(),
            nullable=True,
            comment="Its signing secret, encrypted",
        ),
        sa.Column(
            "last_fired_at",
            sa.DateTime(),
            nullable=True,
            comment="When a call last started something",
        ),
        sa.Column(
            "fire_count",
            sa.Integer(),
            nullable=False,
            comment="How many calls started something",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="A chain or a prompt started from outside, by a signed call",
        info={"extension": "ai_chains"},
    )
    op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""``agent_accounts``: the outside accounts connected to an agent. The account
has no foreign key: the oauth_consumer extension's migrations run on their own."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "010_ai_agents_accounts"
down_revision: Union[str, None] = "009_ai_agents_extension_rules"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INFO = {"source_module": "extensions.ai_agents.BLL_AI_Agents", "extension": "ai_agents"}
TABLE = "agent_accounts"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        sa.Column(
            "agent_id",
            sa.String(),
            sa.ForeignKey("agents.id"),
            nullable=False,
            comment="The ID of the related agent",
        ),
        sa.Column(
            "identity_id",
            sa.String(),
            nullable=False,
            comment="The outside account (an identity of oauth_consumer)",
        ),
        sa.Column(
            "provider",
            sa.String(),
            nullable=False,
            comment="Where the account is (google, microsoft...), set by the server",
        ),
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        comment="An AgentAccount connects an outside account of its user to an "
        "Agent, which then uses no other account at that provider.",
        info=INFO,
    )


def downgrade() -> None:
    op.drop_table(TABLE)

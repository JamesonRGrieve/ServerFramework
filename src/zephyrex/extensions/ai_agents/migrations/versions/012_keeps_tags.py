# SPDX-License-Identifier: AGPL-3.0-or-later
"""``agents.keeps_tags``: whether the agent updates a conversation's tags
after each message. Off for every agent there is."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "012_ai_agents_keeps_tags"
down_revision: Union[str, None] = "011_ai_agents_reply_branch"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "agents"
COLUMN = "keeps_tags"


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN not in present:
        op.add_column(
            TABLE,
            sa.Column(
                COLUMN,
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="Whether it updates a conversation's tags after each "
                "message, at one more model call each time",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN)

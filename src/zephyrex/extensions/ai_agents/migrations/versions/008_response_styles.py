# SPDX-License-Identifier: AGPL-3.0-or-later
"""``conversation_agents``: how the agent's answers in the conversation sound,
a named style, a prompt of one's own, or both. The prompt has no foreign key:
the ai_prompts extension's migrations run on their own."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "008_ai_agents_response_styles"
down_revision: Union[str, None] = "007_ai_agents_running_turns"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "conversation_agents"
COLUMNS = (
    ("response_style", "How the agent's answers in this conversation sound"),
    ("prompt_id", "The ID of the related prompt"),
)


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    for name, comment in COLUMNS:
        if name not in present:
            op.add_column(
                TABLE, sa.Column(name, sa.String(), nullable=True, comment=comment)
            )


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column(TABLE, name)

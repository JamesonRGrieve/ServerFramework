# SPDX-License-Identifier: AGPL-3.0-or-later
"""``conversation_users.favourite``: a participant's own mark."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005_conversations_favourite"
down_revision: Union[str, None] = "004_conversations_shares"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "conversation_users"


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "favourite" not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                "favourite",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="Whether the participant marked it as a favourite",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, "favourite")

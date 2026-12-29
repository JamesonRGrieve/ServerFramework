# SPDX-License-Identifier: AGPL-3.0-or-later
"""``invocation_instances.reply_branch_id``: the branch an answer written
again goes in. No foreign key: the conversations extension's migrations run
on their own."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "011_ai_agents_reply_branch"
down_revision: Union[str, None] = "010_ai_agents_accounts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "invocation_instances"
COLUMN = "reply_branch_id"


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN not in present:
        op.add_column(
            TABLE,
            sa.Column(
                COLUMN,
                sa.String(),
                nullable=True,
                comment="Set by the server: the conversation's branch the answer "
                "goes in; none: its message's",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN)

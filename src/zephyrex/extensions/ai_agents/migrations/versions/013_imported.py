# SPDX-License-Identifier: AGPL-3.0-or-later
"""``agents.imported``: whether the agent's instructions came from a file.
Nothing recorded it before, so every agent there is says no."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "013_ai_agents_imported"
down_revision: Union[str, None] = "012_ai_agents_keeps_tags"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "agents"
COLUMN = "imported"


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
                comment="Whether its instructions came from a file, or it is a "
                "copy of such an agent: someone else may have written them",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN)

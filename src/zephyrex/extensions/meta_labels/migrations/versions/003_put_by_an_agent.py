# SPDX-License-Identifier: AGPL-3.0-or-later
"""``label_links.agent_id``: the agent that put the label there. No foreign
key: the ai_agents extension may not be loaded."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_meta_labels_agent"
down_revision: Union[str, None] = "002_meta_labels_label_fk"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "label_links"
COLUMN = "agent_id"


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN not in present:
        op.add_column(
            TABLE,
            sa.Column(
                COLUMN,
                sa.String(),
                nullable=True,
                comment="Set by the server: the agent that put the label there; "
                "none: a person",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""``provider_instance_agents.enabled``: a provider instance switched off
for one agent. Every link there is stays the pin it was."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "006_ai_agents_provider_off"
down_revision: Union[str, None] = "005_ai_agents_activity_state_integer"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "provider_instance_agents"


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "enabled" not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
                comment="True: a pin. False: switched off for this agent",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, "enabled")

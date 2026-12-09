# SPDX-License-Identifier: AGPL-3.0-or-later
"""ai_agents' ``activities.state`` is INTEGER on every database.

The initial schema created it as INTEGER, but a table built from the model
held it as VARCHAR: the builder mapped an IntEnum (ActivityState) to String.
The builder now maps an int subclass to Integer; this brings a model-built
table to INTEGER too, and leaves a migrated one alone. A value that is not
an integer fails the upgrade loudly.

Downgrade changes nothing: INTEGER is what the initial schema created.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.ColumnTypes import ensure_integer

revision: str = "005_ai_agents_activity_state_integer"
down_revision: Union[str, None] = "004_ai_agents_list_order_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    ensure_integer("activities", "state")


def downgrade() -> None:
    pass

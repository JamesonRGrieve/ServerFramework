# SPDX-License-Identifier: AGPL-3.0-or-later
"""``o_auth_identities.paused``: an outside account whose tokens are handed to
nothing until it is resumed. Every account there is stays in use."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_oauth_consumer_paused"
down_revision: Union[str, None] = "001_oauth_consumer_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "o_auth_identities"


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "paused" not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                "paused",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="Whether nothing may use the account's tokens for now",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, "paused")

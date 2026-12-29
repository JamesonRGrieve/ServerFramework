# SPDX-License-Identifier: AGPL-3.0-or-later
"""``a_p_i_keys.limited_to``: the one record a key reaches. Keys issued
before have none and work as they did."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_auth_api_keys_limited"
down_revision: Union[str, None] = "001_auth_api_keys_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "a_p_i_keys"
COLUMN = "limited_to"


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN not in present:
        op.add_column(
            TABLE,
            sa.Column(
                COLUMN,
                sa.String(),
                nullable=True,
                comment="The one record the key reaches, such as agent:<id>. "
                "None = everything its user can do",
            ),
        )


def downgrade() -> None:
    # Without its limit a limited key would open its user's whole account.
    op.execute(
        sa.text(
            f"UPDATE {TABLE} SET is_revoked = :yes WHERE {COLUMN} IS NOT NULL"
        ).bindparams(sa.bindparam("yes", True, sa.Boolean()))
    )
    op.drop_column(TABLE, COLUMN)

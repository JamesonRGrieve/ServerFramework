# SPDX-License-Identifier: AGPL-3.0-or-later
"""``multifactor_email_codes.tries``: guesses made at a code, which is spent
after a few of them."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a41f0c6d92be"
down_revision: Union[str, None] = "7c1d9e4ab230"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "multifactor_email_codes"
COLUMN = "tries"


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN not in present:
        op.add_column(
            TABLE,
            sa.Column(
                COLUMN,
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="Guesses made at it",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, COLUMN)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""``assets.encrypted`` and ``assets.preview_path``: whether a file is stored
encrypted (none there is), and where its preview is (none has one)."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_attachments_preview"
down_revision: Union[str, None] = "002_attachments_assets_uploader"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "assets"


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "encrypted" not in present:
        op.add_column(
            TABLE,
            sa.Column(
                "encrypted",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="Whether its stored bytes are encrypted",
            ),
        )
    if "preview_path" not in present:
        op.add_column(
            TABLE,
            sa.Column(
                "preview_path",
                sa.String(),
                nullable=True,
                comment="The path of its preview in the same store, if it has one",
            ),
        )


def downgrade() -> None:
    op.drop_column(TABLE, "preview_path")
    op.drop_column(TABLE, "encrypted")

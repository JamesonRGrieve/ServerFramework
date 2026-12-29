# SPDX-License-Identifier: AGPL-3.0-or-later
"""Messages loaded from a conversation file say who wrote them, and when,
according to that file: ``imported_author`` and ``written_at``."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_conversations_imported_messages"
down_revision: Union[str, None] = "002_conversations_list_order_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "messages"
AUTHOR = "Who wrote the message, according to the file it was loaded from"
WRITTEN = "When it was written, according to the file it was loaded from"


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "imported_author" not in columns:
        op.add_column(
            TABLE,
            sa.Column("imported_author", sa.String(), nullable=True, comment=AUTHOR),
        )
    if "written_at" not in columns:
        op.add_column(
            TABLE,
            sa.Column("written_at", sa.DateTime(), nullable=True, comment=WRITTEN),
        )


def downgrade() -> None:
    op.drop_column(TABLE, "written_at")
    op.drop_column(TABLE, "imported_author")

# SPDX-License-Identifier: AGPL-3.0-or-later
"""An uploader's live assets: (created_by_user_id) where not soft-deleted.

The upload quota sums an uploader's live assets on every upload, and an
uploader's reads are filtered on the same column; without this index both
scan the whole table. Built CONCURRENTLY on PostgreSQL and partial on
``deleted_at IS NULL`` where the database supports it; the model declares
the same index (``AssetModel.table_indexes``). See
``database/migrations/IndexOps.py``.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.IndexOps import create_index, drop_index

revision: str = "002_attachments_assets_uploader"
down_revision: Union[str, None] = "001_attachments_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    create_index(
        "ix_assets_created_by_live",
        "assets",
        ["created_by_user_id"],
        where="deleted_at IS NULL",
    )


def downgrade() -> None:
    drop_index("ix_assets_created_by_live", "assets")

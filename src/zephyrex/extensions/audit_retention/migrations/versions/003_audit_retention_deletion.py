# SPDX-License-Identifier: AGPL-3.0-or-later
"""When, why and by whom an archive was deleted (``audit_retention_archives``).

Revision ID: 003_audit_retention_deletion
Revises: 002_audit_retention_archives
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "003_audit_retention_deletion"
down_revision: str | None = "002_audit_retention_archives"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ARCHIVES = "audit_retention_archives"


def _columns() -> list[sa.Column]:
    return [
        sa.Column(
            "deletion_started_at",
            sa.DateTime(),
            nullable=True,
            comment="When ROOT had its file deleted",
        ),
        sa.Column(
            "file_deleted_at",
            sa.DateTime(),
            nullable=True,
            comment="When the store confirmed that its file is deleted",
        ),
        sa.Column(
            "file_deleted_by_user_id",
            sa.String(),
            nullable=True,
            comment="Who had its file deleted",
        ),
        sa.Column(
            "deletion_reason",
            sa.String(),
            nullable=True,
            comment="Why it was deleted",
        ),
    ]


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(ARCHIVES)}
    for column in _columns():
        if column.name not in present:
            op.add_column(ARCHIVES, column)


def downgrade() -> None:
    for column in reversed(_columns()):
        op.drop_column(ARCHIVES, column.name)

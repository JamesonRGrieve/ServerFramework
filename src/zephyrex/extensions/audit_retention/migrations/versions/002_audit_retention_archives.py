# SPDX-License-Identifier: AGPL-3.0-or-later
"""Records of archived audit rows (``audit_retention_archives``).

Revision ID: 002_audit_retention_archives
Revises: 001_audit_retention_initial
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "002_audit_retention_archives"
down_revision: str | None = "001_audit_retention_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ARCHIVES = "audit_retention_archives"


def _said(name: str, kind: sa.types.TypeEngine, comment: str) -> sa.Column:
    return sa.Column(name, kind, nullable=False, comment=comment)


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(ARCHIVES):
        return
    op.create_table(
        ARCHIVES,
        _said("class_name", sa.String(), "The registration whose rows it holds"),
        _said("provider_instance_id", sa.String(), "The store it is in"),
        _said("path", sa.String(), "Its path in that store"),
        _said("sha256", sa.String(), "The SHA-256 of its stored bytes, in hex"),
        _said("size", sa.Integer(), "Its stored length in bytes"),
        _said("row_count", sa.Integer(), "How many rows it holds"),
        _said("key_id", sa.String(), "The id of the key it is encrypted with"),
        sa.Column(
            "created_by_user_id", sa.String(), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column(
            "updated_by_user_id", sa.String(), sa.ForeignKey("users.id"), nullable=True
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Archived audit rows: each file's place, digest and key id",
        info={"extension": "audit_retention"},
    )
    op.create_index(f"ix_{ARCHIVES}_class_name", ARCHIVES, ["class_name"])
    op.create_index(
        f"ix_{ARCHIVES}_provider_instance_id", ARCHIVES, ["provider_instance_id"]
    )
    op.create_index(f"ix_{ARCHIVES}_deleted_at", ARCHIVES, ["deleted_at"])


def downgrade() -> None:
    op.drop_table(ARCHIVES)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Initial migration for audit_retention: legal holds on classes of audit
rows (``audit_retention_holds``).

Revision ID: 001_audit_retention_initial
Revises:
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "001_audit_retention_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = ("ext_audit_retention",)
depends_on: str | Sequence[str] | None = None

HOLDS = "audit_retention_holds"


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(HOLDS):
        return
    op.create_table(
        HOLDS,
        sa.Column(
            "class_name",
            sa.String(),
            nullable=False,
            comment="The registration whose rows are held",
        ),
        sa.Column("reason", sa.String(), nullable=False, comment="Why it was placed"),
        sa.Column(
            "code_reason",
            sa.String(),
            nullable=True,
            comment="The hold declared in code it records; none: placed by hand",
        ),
        sa.Column(
            "released_at",
            sa.DateTime(),
            nullable=True,
            comment="When it was released; none: in place",
        ),
        sa.Column(
            "released_by_user_id",
            sa.String(),
            nullable=True,
            comment="Who released it",
        ),
        sa.Column(
            "release_reason",
            sa.String(),
            nullable=True,
            comment="Why it was released",
        ),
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
        comment=(
            "Legal holds on audit classes: while one is in place, retention "
            "deletes none of the class's rows"
        ),
        info={"extension": "audit_retention"},
    )
    op.create_index(f"ix_{HOLDS}_class_name", HOLDS, ["class_name"])
    op.create_index(f"ix_{HOLDS}_deleted_at", HOLDS, ["deleted_at"])


def downgrade() -> None:
    op.drop_table(HOLDS)

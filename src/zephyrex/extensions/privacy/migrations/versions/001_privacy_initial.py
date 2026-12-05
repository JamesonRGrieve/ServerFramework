# SPDX-License-Identifier: AGPL-3.0-or-later
"""Initial migration for privacy: the erasures retention keeps back
(``privacy_pending_erasures``) and legal holds (``privacy_legal_holds``).

Revision ID: 001_privacy_initial
Revises:
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "001_privacy_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = ("ext_privacy",)
depends_on: str | Sequence[str] | None = None

TABLE_INFO = {"extension": "privacy"}
PENDING = "privacy_pending_erasures"
HOLDS = "privacy_legal_holds"


def _record_columns() -> list:
    """The columns every record carries."""
    return [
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
    ]


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(PENDING):
        op.create_table(
            PENDING,
            sa.Column(
                "user_id", sa.String(), nullable=False, comment="The deleted account"
            ),
            sa.Column(
                "eraser", sa.String(), nullable=False, comment="The eraser kept back"
            ),
            sa.Column(
                "due_at",
                sa.DateTime(),
                nullable=True,
                comment="When it runs; none: kept for good",
            ),
            *_record_columns(),
            comment="Erasures kept back by retention, run when they fall due",
            info=TABLE_INFO,
        )
        op.create_index(f"ix_{PENDING}_user_id", PENDING, ["user_id"])
        op.create_index(f"ix_{PENDING}_deleted_at", PENDING, ["deleted_at"])
    if not inspector.has_table(HOLDS):
        op.create_table(
            HOLDS,
            sa.Column(
                "user_id",
                sa.String(),
                nullable=False,
                comment="The user whose data is held",
            ),
            sa.Column(
                "reason", sa.String(), nullable=False, comment="Why it was placed"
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
            *_record_columns(),
            comment=(
                "Legal holds: while one is in place, nothing of its user is "
                "erased or purged"
            ),
            info=TABLE_INFO,
        )
        op.create_index(f"ix_{HOLDS}_user_id", HOLDS, ["user_id"])
        op.create_index(f"ix_{HOLDS}_deleted_at", HOLDS, ["deleted_at"])


def downgrade() -> None:
    op.drop_table(HOLDS)
    op.drop_table(PENDING)

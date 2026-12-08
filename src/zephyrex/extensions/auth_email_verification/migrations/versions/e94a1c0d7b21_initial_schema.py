# SPDX-License-Identifier: AGPL-3.0-or-later
"""initial schema for auth_email_verification

Revision ID: e94a1c0d7b21
Revises:
Create Date: 2026-12-08 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e94a1c0d7b21"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = ("ext_auth_email_verification",)
depends_on: Union[str, Sequence[str], None] = None

TABLE = "auth_email_verification_tokens"


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        TABLE,
        sa.Column(
            "user_id",
            sa.String(),
            nullable=False,
            comment="The account whose email the link proves",
        ),
        sa.Column(
            "email",
            sa.String(),
            nullable=False,
            comment="The address the link was sent to, and the only one it proves",
        ),
        sa.Column(
            "code_hash",
            sa.String(),
            nullable=False,
            comment="bcrypt hash of the raw token code",
        ),
        sa.Column(
            "code_salt",
            sa.String(),
            nullable=False,
            comment="Salt used when hashing the token code",
        ),
        sa.Column(
            "code_fingerprint",
            sa.String(),
            nullable=True,
            comment="HMAC-SHA256 fingerprint of the raw token, for lookup",
        ),
        sa.Column(
            "expires_at", sa.DateTime(), nullable=False, comment="UTC expiry timestamp"
        ),
        sa.Column(
            "is_used",
            sa.Boolean(),
            nullable=False,
            comment="Whether this token has been redeemed",
        ),
        sa.Column(
            "used_at",
            sa.DateTime(),
            nullable=True,
            comment="When the token was redeemed, if any",
        ),
        sa.Column(
            "created_ip",
            sa.String(),
            nullable=True,
            comment="IP address that generated the token",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
        comment="Email verify-link one-time tokens (#94)",
        info={
            "source_module": (
                "zephyrex.extensions.auth_email_verification."
                "BLL_Auth_EmailVerification"
            ),
            "extension": "auth_email_verification",
        },
    )
    op.create_index(f"ix_{TABLE}_code_fingerprint", TABLE, ["code_fingerprint"])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(f"ix_{TABLE}_code_fingerprint", table_name=TABLE)
    op.drop_table(TABLE)

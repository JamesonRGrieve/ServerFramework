# SPDX-License-Identifier: AGPL-3.0-or-later
"""add multifactor_email_codes, the codes emailed to MFA methods (SFO #121)

Revision ID: 7c1d9e4ab230
Revises: e52c7c5c5717
Create Date: 2026-12-29 00:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "7c1d9e4ab230"
down_revision: Union[str, None] = "e52c7c5c5717"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "multifactor_email_codes",
        sa.Column(
            "multifactor_method_id",
            sa.String(),
            nullable=False,
            comment="Foreign key to multifactor_methods table",
        ),
        sa.Column(
            "code_fingerprint",
            sa.String(),
            nullable=True,
            comment="HMAC of the method and code (write-only)",
        ),
        sa.Column(
            "expires_at",
            sa.DateTime(),
            nullable=False,
            comment="When it stops being redeemable",
        ),
        sa.Column(
            "used_at",
            sa.DateTime(),
            nullable=True,
            comment="When it was spent, or replaced by a newer code",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(
            ["multifactor_method_id"],
            ["multifactor_methods.id"],
            name="fk_email_codes_mfa_method",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="Codes emailed to MFA methods, single use",
        info={
            "source_module": "zephyrex.extensions.auth_mfa.BLL_Auth_MFA",
            "extension": "auth_mfa",
        },
    )
    op.create_index(
        "ix_multifactor_email_codes_multifactor_method_id",
        "multifactor_email_codes",
        ["multifactor_method_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_multifactor_email_codes_multifactor_method_id",
        table_name="multifactor_email_codes",
    )
    op.drop_table("multifactor_email_codes")

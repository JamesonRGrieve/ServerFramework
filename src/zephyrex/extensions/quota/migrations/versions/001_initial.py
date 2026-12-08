# SPDX-License-Identifier: AGPL-3.0-or-later
"""Initial migration for quota: `quotas`, the persisted caps.

The Inspector guard makes it a no-op on a database that already has the table
(made from the models before this extension shipped migrations).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "001_quota_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = ("ext_quota",)
depends_on: Union[str, Sequence[str], None] = None

TABLE_INFO = {
    "source_module": "zephyrex.extensions.quota.BLL_QuotaLedger",
    "extension": "quota",
}


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if _has_table("quotas"):
        return
    op.create_table(
        "quotas",
        sa.Column(
            "user_id", sa.String(), nullable=True, comment="The user it caps, if any"
        ),
        sa.Column(
            "team_id", sa.String(), nullable=True, comment="The team it caps, if any"
        ),
        sa.Column(
            "ability",
            sa.String(),
            nullable=False,
            comment="The ability it caps, e.g. 'ai_tokens'",
        ),
        sa.Column(
            "period",
            sa.String(),
            nullable=False,
            comment="minute, hour, day, month ...",
        ),
        sa.Column(
            "period_key",
            sa.String(),
            nullable=False,
            comment="The period it is for, e.g. '2026-12' for a month",
        ),
        sa.Column(
            "unit_limit",
            sa.Integer(),
            nullable=True,
            comment="Units allowed in the period; none caps nothing",
        ),
        sa.Column(
            "consumed", sa.Integer(), nullable=False, comment="Units used in the period"
        ),
        sa.Column(
            "unit",
            sa.String(),
            nullable=False,
            comment="What a unit is: call, token ...",
        ),
        sa.Column(
            "limit_usd_micros",
            sa.BigInteger(),
            nullable=True,
            comment="Spend allowed, in millionths of a dollar; none caps nothing",
        ),
        sa.Column(
            "consumed_usd_micros",
            sa.BigInteger(),
            nullable=False,
            comment="Spend so far, in millionths of a dollar",
        ),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Per-user / per-team caps on an ability's use and spend in a period",
        info=TABLE_INFO,
    )
    op.create_index(
        "ix_quotas_ability_owner", "quotas", ["ability", "user_id", "team_id"]
    )


def downgrade() -> None:
    if _has_table("quotas"):
        op.drop_index("ix_quotas_ability_owner", table_name="quotas")
        op.drop_table("quotas")

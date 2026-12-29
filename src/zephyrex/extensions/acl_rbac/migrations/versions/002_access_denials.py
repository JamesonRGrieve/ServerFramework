# SPDX-License-Identifier: AGPL-3.0-or-later
"""``access_denials``: who may not reach a record, whatever grants it
(qq #813). Empty at first, when it changes nothing."""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_acl_rbac_denials"
down_revision: Union[str, None] = "001_acl_rbac_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "access_denials"
LEVELS = ("view", "execute", "copy", "edit", "delete", "share")


def _named(column: str, table: str) -> sa.Column:
    return sa.Column(column, sa.String(), sa.ForeignKey(f"{table}.id"), nullable=True)


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(TABLE):
        return
    op.create_table(
        TABLE,
        _named("user_id", "users"),
        _named("team_id", "teams"),
        _named("role_id", "roles"),
        sa.Column("resource_type", sa.String(), nullable=False),
        sa.Column("resource_id", sa.String(), nullable=False),
        *(sa.Column(f"deny_{level}", sa.Boolean(), nullable=False) for level in LEVELS),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("denied_by_user_id", sa.String(), nullable=True),
        sa.Column("id", sa.String(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        comment="Who may not reach a record, whatever grants it",
        info={
            "source_module": "zephyrex.extensions.acl_rbac.BLL_ACL",
            "extension": "acl_rbac",
        },
    )
    op.create_index(f"ix_{TABLE}_deleted_at", TABLE, ["deleted_at"])
    op.create_index(f"ix_{TABLE}_resource", TABLE, ["resource_type", "resource_id"])


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_resource", table_name=TABLE)
    op.drop_index(f"ix_{TABLE}_deleted_at", table_name=TABLE)
    op.drop_table(TABLE)

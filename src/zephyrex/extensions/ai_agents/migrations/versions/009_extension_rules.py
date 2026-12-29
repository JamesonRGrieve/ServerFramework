# SPDX-License-Identifier: AGPL-3.0-or-later
"""``team_extensions`` and ``user_extensions``: which extensions a team's
agents and chains may use, and each user's own choice where the team leaves
it to them. Both start empty: everything stays as it was."""

from typing import Any, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "009_ai_agents_extension_rules"
down_revision: Union[str, None] = "008_ai_agents_response_styles"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INFO = {
    "source_module": "extensions.ai_agents.BLL_AI_ExtensionRules",
    "extension": "ai_agents",
}
TEAMS = "team_extensions"
USERS = "user_extensions"


def _create(table: str, owner: str, choice: Any, comment: str) -> None:
    if sa.inspect(op.get_bind()).has_table(table):
        return
    op.create_table(
        table,
        sa.Column(
            f"{owner}_id",
            sa.String(),
            sa.ForeignKey(f"{owner}s.id"),
            nullable=False,
            comment=f"The ID of the related {owner}",
        ),
        sa.Column(
            "extension_id",
            sa.String(),
            sa.ForeignKey("extensions.id"),
            nullable=False,
            comment="The ID of the related extension",
        ),
        choice,
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("created_by_user_id", sa.String(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("updated_by_user_id", sa.String(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("deleted_by_user_id", sa.String(), nullable=True),
        comment=comment,
        info=INFO,
    )
    op.create_index(f"ix_{table}_{owner}_id", table, [f"{owner}_id"])


def upgrade() -> None:
    _create(
        TEAMS,
        "team",
        sa.Column(
            "rule",
            sa.String(),
            nullable=False,
            comment="off or on for the whole team, or up to each user",
        ),
        "A TeamExtension says whether a Team's agents and chains may use an "
        "Extension: never, always, or as each user chooses.",
    )
    _create(
        USERS,
        "user",
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            comment="Whether the user's agents and chains may use it",
        ),
        "A UserExtension is a User's own choice whether their agents and "
        "chains may use an Extension, where their Team leaves it to them.",
    )


def downgrade() -> None:
    op.drop_table(USERS)
    op.drop_table(TEAMS)

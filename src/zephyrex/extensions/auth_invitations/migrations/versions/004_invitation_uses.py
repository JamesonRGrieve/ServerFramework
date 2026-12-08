# SPDX-License-Identifier: AGPL-3.0-or-later
"""Count an invitation's acceptances on the invitation.

``max_uses`` was enforced by counting accepted invitee rows before writing a
new one, so two redemptions of the last use could both count below the
limit and both win. ``invitations.uses`` is taken by one conditional UPDATE
(``uses < max_uses``) instead. This adds it, filled with each invitation's
live accepted invitees, the count the old check made.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "004_auth_invitations_uses"
down_revision: Union[str, None] = "003_auth_invitations_unique_live_codes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "invitations"

_invitations = sa.table(
    "invitations", sa.column("id", sa.String), sa.column("uses", sa.Integer)
)
_invitees = sa.table(
    "invitees",
    sa.column("invitation_id", sa.String),
    sa.column("accepted_at", sa.DateTime),
    sa.column("deleted_at", sa.DateTime),
)


def upgrade() -> None:
    if "uses" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}:
        op.add_column(
            TABLE,
            sa.Column(
                "uses",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="Set by the server: how many times it was accepted",
            ),
        )
    accepted = (
        sa.select(sa.func.count())
        .where(
            _invitees.c.invitation_id == _invitations.c.id,
            _invitees.c.accepted_at.isnot(None),
            _invitees.c.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    op.execute(sa.update(_invitations).values(uses=accepted))


def downgrade() -> None:
    op.drop_column(TABLE, "uses")

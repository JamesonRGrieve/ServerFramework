# SPDX-License-Identifier: AGPL-3.0-or-later
"""Mark which acceptances took one of their invitation's uses.

``invitations.uses`` (004) counts acceptances, and deleting an acceptance
gives its use back. Only a row whose acceptance took a use may give one
back, and only once, so the invitee row records it: ``took_use``. Filled
the way 004 counted ``uses``: each live accepted row took one.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "005_auth_invitations_invitee_took_use"
down_revision: Union[str, None] = "004_auth_invitations_uses"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "invitees"

_invitees = sa.table(
    TABLE,
    sa.column("took_use", sa.Boolean),
    sa.column("accepted_at", sa.DateTime),
    sa.column("deleted_at", sa.DateTime),
)


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if "took_use" not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                "took_use",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment="Set by the server: this acceptance took one of the invitation's uses",
            ),
        )
    op.execute(
        sa.update(_invitees)
        .where(_invitees.c.accepted_at.isnot(None), _invitees.c.deleted_at.is_(None))
        .values(took_use=True)
    )


def downgrade() -> None:
    op.drop_column(TABLE, "took_use")

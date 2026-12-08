# SPDX-License-Identifier: AGPL-3.0-or-later
"""No two live invitations share a code.

A code admits whoever presents it, and the lookup took the first row that
held it: two invitations sharing one (a caller could choose any code, even
another team's) made the code name whichever row the database returned.
New codes are checked when set; this makes the rule hold in the database.

Existing duplicates among live (not soft-deleted) invitations keep the code
on the newest and lose it on the others, which can still be answered by
their invitee rows. A unique index over live codes then holds the rule.

The downgrade drops the index; codes cleared by the upgrade stay cleared.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_auth_invitations_unique_live_codes"
down_revision: Union[str, None] = "002_auth_invitations_direct_invitees"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX = "uq_invitations_live_code"
# As the model declares it (InvitationModel.table_indexes), frozen here.
LIVE_CODE = "code IS NOT NULL AND deleted_at IS NULL"

_invitations = sa.table(
    "invitations",
    sa.column("id", sa.String),
    sa.column("code", sa.String),
    sa.column("created_at", sa.DateTime),
    sa.column("deleted_at", sa.DateTime),
)


def _clear_duplicate_codes(bind: sa.engine.Connection) -> None:
    live = sa.and_(_invitations.c.code.isnot(None), _invitations.c.deleted_at.is_(None))
    shared = (
        sa.select(_invitations.c.code)
        .where(live)
        .group_by(_invitations.c.code)
        .having(sa.func.count() > 1)
    )
    for (code,) in bind.execute(shared).all():
        rows = bind.execute(
            sa.select(_invitations.c.id)
            .where(live, _invitations.c.code == code)
            .order_by(_invitations.c.created_at.desc(), _invitations.c.id.desc())
        ).all()
        stale = [row.id for row in rows[1:]]
        bind.execute(
            sa.update(_invitations)
            .where(_invitations.c.id.in_(stale))
            .values(code=None)
        )


def upgrade() -> None:
    bind = op.get_bind()
    if INDEX in {i["name"] for i in sa.inspect(bind).get_indexes("invitations")}:
        return
    _clear_duplicate_codes(bind)
    op.create_index(
        INDEX,
        "invitations",
        ["code"],
        unique=True,
        postgresql_where=sa.text(LIVE_CODE),
        sqlite_where=sa.text(LIVE_CODE),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name="invitations")

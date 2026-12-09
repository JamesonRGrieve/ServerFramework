# SPDX-License-Identifier: AGPL-3.0-or-later
"""users_email_verified_at

Revision ID: users_email_verified_at
Revises: provider_extensions_dedup

``users.email_verified_at`` (#94): when the account's current email was
last proved its owner's (single sign-on vouching for it, a magic link or a
verify link to it); cleared when the email changes. Nullable: every
existing account starts unverified, and is verified by its next such proof.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "users_email_verified_at"
down_revision: Union[str, None] = "provider_extensions_dedup"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "users"
COLUMN = "email_verified_at"


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN in columns:
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(
            sa.Column(
                COLUMN,
                sa.DateTime(),
                nullable=True,
                comment=(
                    "When the account's current email was last proved its "
                    "owner's (single sign-on vouching for it, a magic link or "
                    "a verify link to it); cleared when the email changes. Set "
                    "only by such a proof"
                ),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(COLUMN)

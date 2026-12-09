# SPDX-License-Identifier: AGPL-3.0-or-later
"""ldap_directories.emails_verified: the directory's promise that its email
addresses are verified (#90).

Under invite-only registration a directory account's email claims an
invitation to it only when the directory record declares this; directories
are not all trustworthy for email. Existing directories get ``false``, so
invite-only registration keeps refusing their new accounts until an
administrator sets it.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_ldap_consumer_emails_verified"
down_revision: Union[str, None] = "002_ldap_consumer_id_attribute_is_stable"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "ldap_directories"
COLUMN = "emails_verified"


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}
    if COLUMN in columns:
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(
            sa.Column(
                COLUMN,
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
                comment=(
                    "The directory's email addresses are verified: under "
                    "invite-only registration, an account's email claims an "
                    "invitation to it"
                ),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(COLUMN)

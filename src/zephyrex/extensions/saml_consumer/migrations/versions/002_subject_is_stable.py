# SPDX-License-Identifier: AGPL-3.0-or-later
"""saml_identity_providers.subject_is_stable: the IdP's promise that the
identifier users are linked by is never reassigned.

Users were linked by whatever the IdP asserted: an emailAddress or
unspecified NameID, or any ``identity_attribute`` (``mail``, ``uid``). Such
a value can be reassigned to another person, who would then sign in as the
account linked to it. A link key must now be a persistent NameID or a
stable-id attribute (lib/StableSubject.py), unless the IdP is marked
``subject_is_stable``.

Existing IdPs get ``false``: one keyed on a mutable identifier refuses
sign-ins (401 ``mutable_subject``, with the change to make) until its
administrator switches it to a stable key or sets the flag.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_saml_consumer_subject_is_stable"
down_revision: Union[str, None] = "001_saml_consumer_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "saml_identity_providers"
COLUMN = "subject_is_stable"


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
                comment="The IdP never reassigns the identifier users are linked by",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(COLUMN)

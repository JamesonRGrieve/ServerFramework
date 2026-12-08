# SPDX-License-Identifier: AGPL-3.0-or-later
"""ldap_directories.id_attribute_is_stable: the directory's promise that
id_attribute's value is never reassigned.

People were linked by whatever attribute a directory was configured with;
only its name was checked. A ``uid``, ``mail`` or ``cn`` can be renamed or
given to someone else, who would then sign in as the account linked to it.
id_attribute must now be a stable id (entryUUID, objectGUID, nsUniqueId,
ipaUniqueID; lib/StableSubject.py) unless the directory is marked
``id_attribute_is_stable``.

Existing directories get ``false``: one keyed on another attribute refuses
sign-ins (403, with the change to make) until its administrator switches
id_attribute to a stable id or sets the flag.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_ldap_consumer_id_attribute_is_stable"
down_revision: Union[str, None] = "001_ldap_consumer_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "ldap_directories"
COLUMN = "id_attribute_is_stable"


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
                comment="The directory never reassigns id_attribute's value",
            )
        )


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column(COLUMN)

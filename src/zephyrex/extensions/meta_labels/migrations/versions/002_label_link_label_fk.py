# SPDX-License-Identifier: AGPL-3.0-or-later
"""A label link's ``label_id`` is a foreign key to ``labels``.

001 made ``label_links.label_id`` a plain string, so a link could name a
label that never existed (the generic POST /v1/label-links checked
nothing). Links that name no label row are dropped first, as they name
nothing a client could show; then the table is rebuilt (batch mode, for
SQLite) with a named constraint. A database whose table was made from the
current model already has the key, and is left as it is.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "002_meta_labels_label_fk"
down_revision: Union[str, None] = "001_meta_labels_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "label_links"
CONSTRAINT = "fk_label_links_label_id_labels"


def _keyed() -> bool:
    """Whether ``label_links.label_id`` already references ``labels``."""
    inspector = sa.inspect(op.get_bind())
    return any(
        key.get("referred_table") == "labels"
        and key.get("constrained_columns") == ["label_id"]
        for key in inspector.get_foreign_keys(TABLE)
    )


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not (inspector.has_table(TABLE) and inspector.has_table("labels")):
        return
    if _keyed():
        return
    op.execute(
        sa.text("DELETE FROM label_links WHERE label_id NOT IN (SELECT id FROM labels)")
    )
    with op.batch_alter_table(TABLE) as batch:
        batch.create_foreign_key(CONSTRAINT, "labels", ["label_id"], ["id"])


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(TABLE):
        return
    named = {key.get("name") for key in inspector.get_foreign_keys(TABLE)}
    if CONSTRAINT in named:
        with op.batch_alter_table(TABLE) as batch:
            batch.drop_constraint(CONSTRAINT, type_="foreignkey")

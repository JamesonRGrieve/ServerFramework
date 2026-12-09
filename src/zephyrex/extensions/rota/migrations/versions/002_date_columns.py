# SPDX-License-Identifier: AGPL-3.0-or-later
"""rota's date columns are DATE on every database.

Its 001 created them as DATE, but a table built from the model held them as
VARCHAR (the builder mapped date to String, which PostgreSQL refused to
bind against a DATE: every write of one failed). The builder now maps date
to Date; this brings a model-built table to DATE too, and leaves a migrated
one alone. A value that is not a date fails the upgrade loudly.

Downgrade changes nothing: DATE is what 001 created.
"""

from typing import Sequence, Union

from zephyrex.database.migrations.ColumnTypes import ensure_date

revision: str = "002_rota_date_columns"
down_revision: Union[str, None] = "001_rota_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    ensure_date("rotas", "starts_on")
    ensure_date("rota_swaps", "night")


def downgrade() -> None:
    pass

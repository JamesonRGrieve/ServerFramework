# SPDX-License-Identifier: AGPL-3.0-or-later
"""``persons.birth_date`` becomes text: ``YYYY-MM-DD``, or ``--MM-DD`` when
the year is unknown (a birthday without a year).

Upgrade keeps each stored datetime's calendar date. The column never held a
zone (a naive DateTime), so there is none to keep; a time of day other than
midnight cannot be kept in a date and is dropped, the count logged.

Downgrade turns ``YYYY-MM-DD`` back into midnight that day. A birthday
without a year has no datetime: it becomes NULL, the count logged.

The column is swapped (add, copy, drop, rename) rather than retyped, so
SQLite never rebuilds ``persons``, which other tables reference.
"""

import logging
from datetime import date, datetime
from typing import Any, List, Optional, Sequence, Tuple, Union

import sqlalchemy as sa
from alembic import op

revision: str = "003_genealogy_birth_date_text"
down_revision: Union[str, None] = "002_genealogy_person_cards"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_INFO = {"extension": "genealogy"}

TABLE = "persons"
COLUMN = "birth_date"
SWAP = "birth_date_swap"
COMMENT = "Date of birth: YYYY-MM-DD, or --MM-DD when the year is unknown"
COMMENT_BEFORE = "Date of birth"

log = logging.getLogger("alembic.runtime.migration")


def _stored(value: Any) -> Optional[datetime]:
    """A stored DateTime as a datetime: SQLite hands back its text."""
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    return datetime.fromisoformat(str(value).strip().replace(" ", "T"))


def _rows() -> List[Tuple[str, Any]]:
    return [
        (row[0], row[1])
        for row in op.get_bind().execute(
            sa.text(f"SELECT id, {COLUMN} FROM {TABLE} WHERE {COLUMN} IS NOT NULL")
        )
    ]


def _swap(column_type: Any, comment: str, values: List[dict]) -> None:
    op.add_column(TABLE, sa.Column(SWAP, column_type, nullable=True, comment=comment))
    if values:
        # Bound as the column's type: SQLite stores a datetime as its dialect
        # writes (and reads) one.
        update = sa.text(
            f"UPDATE {TABLE} SET {SWAP} = :value WHERE id = :id"
        ).bindparams(sa.bindparam("value", type_=column_type))
        op.get_bind().execute(update, values)
    op.drop_column(TABLE, COLUMN)
    op.execute(f"ALTER TABLE {TABLE} RENAME COLUMN {SWAP} TO {COLUMN}")


def upgrade() -> None:
    values, timed = [], 0
    for row_id, stored in _rows():
        moment = _stored(stored)
        if moment is None:
            continue
        if moment.time() != datetime.min.time():
            timed += 1
        values.append({"id": row_id, "value": moment.date().isoformat()})
    if timed:
        log.warning(
            "genealogy: %d birth date(s) had a time of day, which a date "
            "cannot hold; their calendar date is kept",
            timed,
        )
    _swap(sa.String(), COMMENT, values)


def downgrade() -> None:
    values, yearless = [], 0
    for row_id, text in _rows():
        text = str(text).strip()
        if text.startswith("--"):
            yearless += 1
            continue
        values.append({"id": row_id, "value": datetime.fromisoformat(text)})
    if yearless:
        log.warning(
            "genealogy: %d birthday(s) without a year have no datetime; "
            "their birth date is cleared",
            yearless,
        )
    _swap(sa.DateTime(), COMMENT_BEFORE, values)

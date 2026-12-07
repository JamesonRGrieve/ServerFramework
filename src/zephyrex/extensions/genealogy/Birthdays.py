# SPDX-License-Identifier: AGPL-3.0-or-later
"""A birth date whose year may be unknown.

``birth_date`` is ISO 8601 text: ``YYYY-MM-DD`` when the year is known,
``--MM-DD`` (a month and day, every year) when it is not. Anything else is
refused. A birthday without a year still comes round every year; it just
gives no age.
"""

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Optional

_FULL = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_YEARLESS = re.compile(r"^--(\d{2})-(\d{2})$")
# A leap year: a yearless 29 February is a real birthday.
_ANY_LEAP_YEAR = 2000


@dataclass(frozen=True)
class Birthday:
    month: int
    day: int
    year: Optional[int] = None

    def __str__(self) -> str:
        if self.year is None:
            return f"--{self.month:02d}-{self.day:02d}"
        return f"{self.year:04d}-{self.month:02d}-{self.day:02d}"

    @property
    def origin(self) -> date:
        """The day itself; in a leap year standing in for an unknown one."""
        return date(
            self.year if self.year is not None else _ANY_LEAP_YEAR,
            self.month,
            self.day,
        )


def parse_birthday(value: Any) -> Optional[Birthday]:
    """``value`` (``YYYY-MM-DD`` or ``--MM-DD``) as a Birthday; None when
    empty. Raises ValueError for anything else, a date that does not exist
    included."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("birth_date is text: YYYY-MM-DD, or --MM-DD without a year")
    text = value.strip()
    full = _FULL.match(text)
    if full:
        year, month, day = (int(part) for part in full.groups())
        _real(year, month, day)
        return Birthday(month, day, year)
    yearless = _YEARLESS.match(text)
    if yearless:
        month, day = (int(part) for part in yearless.groups())
        _real(_ANY_LEAP_YEAR, month, day)
        return Birthday(month, day)
    raise ValueError(
        f"birth_date {value!r} is not YYYY-MM-DD, or --MM-DD without a year"
    )


def _real(year: int, month: int, day: int) -> None:
    try:
        date(year, month, day)
    except ValueError:
        raise ValueError(f"birth_date: there is no such day ({year}-{month}-{day})")


def canonical_birth_date(value: Any) -> Optional[str]:
    """``value`` validated and in canonical form; None when empty."""
    birthday = parse_birthday(value)
    return str(birthday) if birthday is not None else None

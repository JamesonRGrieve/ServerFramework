# SPDX-License-Identifier: AGPL-3.0-or-later
"""Birth dates with or without a year: what is accepted, in what form; how
GEDCOM reads and writes one; and that a year-less one gives no age."""

from datetime import date

import pytest

from zephyrex.extensions.genealogy.Birthdays import (
    Birthday,
    canonical_birth_date,
    parse_birthday,
)
from zephyrex.extensions.genealogy.GEDCOM import (
    ExportPerson,
    dumps,
    format_birth_date,
    parse,
    parse_birth_date,
)
from zephyrex.extensions.genealogy.Reminders import occasion


class TestTheForm:
    @pytest.mark.parametrize(
        "text, birthday",
        [
            ("1990-07-12", Birthday(7, 12, 1990)),
            ("--07-12", Birthday(7, 12)),
            ("--02-29", Birthday(2, 29)),
            ("2024-02-29", Birthday(2, 29, 2024)),
            (" --07-12 ", Birthday(7, 12)),
        ],
    )
    def test_accepted(self, text: str, birthday: Birthday) -> None:
        assert parse_birthday(text) == birthday
        assert canonical_birth_date(text) == text.strip()

    @pytest.mark.parametrize("empty", [None, ""])
    def test_none(self, empty: object) -> None:
        assert canonical_birth_date(empty) is None

    @pytest.mark.parametrize(
        "text",
        [
            "1990-07-12T00:00:00",
            "--02-30",
            "2023-02-29",
            "--00-10",
            "--13-01",
            "--7-12",
            "1990-7-12",
            "07-12",
            "--07-12-1990",
            "12 JUL",
        ],
    )
    def test_refused(self, text: str) -> None:
        with pytest.raises(ValueError, match="birth_date"):
            canonical_birth_date(text)

    def test_text_only(self) -> None:
        with pytest.raises(ValueError, match="text"):
            canonical_birth_date(date(1990, 7, 12))

    def test_a_yearless_day_stands_in_a_leap_year(self) -> None:
        assert Birthday(2, 29).origin == date(2000, 2, 29)
        assert Birthday(7, 12, 1990).origin == date(1990, 7, 12)


class TestGEDCOM:
    @pytest.mark.parametrize(
        "value, expected",
        [
            ("12 JUL 1990", "1990-07-12"),
            ("12 JUL", "--07-12"),
            ("(12 JUL)", "--07-12"),
            ("( 29 FEB )", "--02-29"),
            ("30 FEB", None),
            ("JUL 1990", None),
            ("ABT 1990", None),
            ("(about the summer)", None),
        ],
    )
    def test_reading(self, value: str, expected: object) -> None:
        assert parse_birth_date(value) == expected

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("1990-07-12", "12 JUL 1990"),
            ("--07-12", "(12 JUL)"),
            ("garbage", None),
        ],
    )
    def test_writing(self, value: str, expected: object) -> None:
        assert format_birth_date(value) == expected

    def test_a_partial_birth_date_still_goes_to_the_notes(self) -> None:
        text = "\n".join(
            [
                "0 HEAD",
                "1 GEDC",
                "2 VERS 5.5.1",
                "0 @I1@ INDI",
                "1 NAME A",
                "1 BIRT",
                "2 DATE JUL 1990",
                "0 @I2@ INDI",
                "1 NAME B",
                "1 BIRT",
                "2 DATE 12 JUL",
                "0 TRLR",
            ]
        )
        people = parse(text).people
        assert people["@I1@"].birth_date is None
        assert people["@I1@"].notes == ["Born: JUL 1990"]
        assert people["@I2@"].birth_date == "--07-12"
        assert people["@I2@"].notes == []

    def test_round_trip(self) -> None:
        text = dumps(
            [
                ExportPerson("p1", "Kit", birth_date="--07-12"),
                ExportPerson("p2", "Ada", birth_date="1815-12-10"),
            ],
            [],
        )
        births = {p.name: p.birth_date for p in parse(text).people.values()}
        assert births == {"Kit": "--07-12", "Ada": "1815-12-10"}


class TestNoAge:
    TODAY = date(2026, 6, 7)

    def test_without_a_year(self) -> None:
        found = occasion(
            "birthday", "p", "Kit", Birthday(6, 14).origin, self.TODAY, year_known=False
        )
        assert (found.on, found.days, found.years) == (date(2026, 6, 14), 7, None)

    def test_with_one(self) -> None:
        found = occasion("birthday", "p", "Ada", date(1990, 6, 14), self.TODAY)
        assert found.years == 36

    def test_a_yearless_leap_day_falls_on_the_28th(self) -> None:
        found = occasion(
            "birthday", "p", "Lee", Birthday(2, 29).origin, self.TODAY, year_known=False
        )
        assert (found.on, found.years) == (date(2027, 2, 28), None)

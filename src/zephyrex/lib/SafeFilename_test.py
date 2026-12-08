# SPDX-License-Identifier: AGPL-3.0-or-later
"""``safe_filename``: a name safe in a file system and a quoted header."""

import pytest

from zephyrex.lib.SafeFilename import safe_filename


@pytest.mark.parametrize(
    "text, expected",
    [
        ("My Book", "My-Book"),
        ("Cule Family/Tree", "Cule-Family-Tree"),
        ("../../etc/passwd", "etc-passwd"),
        ('a"b;c', "a-b-c"),
        ("line\r\nbreak", "line-break"),
        ("café", "caf"),
        ("v1.2_final-cut", "v1.2_final-cut"),
        ("..", "file"),
        ("", "file"),
        (None, "file"),
    ],
)
def test_a_name_is_made_safe(text, expected) -> None:
    assert safe_filename(text) == expected


def test_the_fallback_stands_in_for_nothing_left() -> None:
    assert safe_filename("///", fallback="book") == "book"


def test_a_long_name_is_cut_and_still_trimmed() -> None:
    assert safe_filename("a" * 100, max_length=80) == "a" * 80
    # Cut on a separator, the trailing one goes too.
    assert safe_filename("ab cd", max_length=3) == "ab"


@pytest.mark.parametrize("text", ['x"y', "x\ny", "x;y", "x\\y", "x/y", "x\x00y"])
def test_nothing_that_breaks_a_header_or_a_path_survives(text) -> None:
    name = safe_filename(text)
    assert not set(name) & set('"\r\n;\\/\x00')

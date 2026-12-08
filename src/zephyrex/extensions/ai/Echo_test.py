# SPDX-License-Identifier: AGPL-3.0-or-later
"""echo_ratio and echoes, held to the cases both editions share
(echo_cases.json), and the module's own surface."""

import json
import unicodedata
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.ai.Echo import echo_ratio, echoes, words

CASES_PATH = Path(__file__).with_name("echo_cases.json")
CASES: Dict[str, Any] = json.loads(CASES_PATH.read_text(encoding="utf-8"))


def _named(cases: List[Dict[str, Any]]) -> List[Any]:
    return [pytest.param(case, id=case["name"]) for case in cases]


@pytest.mark.parametrize("case", _named(CASES["cases"]))
def test_a_shared_case(case: Dict[str, Any]) -> None:
    ratio = max(
        (echo_ratio(case["text"], source) for source in case["sources"]),
        default=0.0,
    )
    assert round(ratio, 4) == case["ratio"]
    assert echoes(case["text"], case["sources"], CASES["overlap"]) is case["echoes"]


def test_the_cases_cover_what_both_editions_must_agree_on() -> None:
    names = " ".join(case["name"] for case in CASES["cases"])
    for covered in (
        "under three words",
        "empty source",
        "curly",
        "repeated trigrams",
        "placeholder",
        "snake_case",
        "_emphasis_",
        "decomposed",
        "digits",
        "run105e",
    ):
        assert covered in names, covered
    decomposed = next(c for c in CASES["cases"] if "decomposed" in c["name"])
    assert unicodedata.normalize("NFC", decomposed["text"]) != decomposed["text"]


def test_words_are_found_as_both_editions_find_them() -> None:
    assert words("She said “Don’t” — snake_case _Whispers_ {{name}} 2d6") == [
        "she",
        "said",
        "don't",
        "snake",
        "case",
        "whispers",
        "2d6",
    ]


def test_echoes_needs_something_repeated_whatever_the_threshold() -> None:
    assert not echoes("the cat sat down", [""], 0.0)
    assert not echoes("the cat sat down", [], 0.0)
    assert not echoes("two words", ["two words"], 0.0)
    assert echoes("the cat sat down", ["the cat sat"], 0.0)

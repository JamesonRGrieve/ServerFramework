# SPDX-License-Identifier: AGPL-3.0-or-later
"""Naming reproduces stringcase 1.2.0 byte for byte (2026-12-08).

Names derived through these functions are already stored (seeded
``Root_<Provider>`` instances and rotations, which two migrations match
by name) and generated (SDK, GraphQL and class names), so a port that
"fixed" a quirk would rename them. Naming_golden.json holds stringcase's
output for every directory, module, class and declared name in the tree
at the swap, each ``_``-separated part of them, and edge cases (leading,
trailing and doubled underscores, digits, runs of capitals, other
separators, empty, non-ASCII). It was built with stringcase installed,
so the values stay checkable after it is removed."""

import json
from pathlib import Path
from typing import Dict

import pytest

from zephyrex.lib import Naming

FUNCS = (
    "camelcase",
    "capitalcase",
    "pascalcase",
    "snakecase",
    "spinalcase",
    "titlecase",
)
_GOLDEN_FILE = json.loads(
    Path(__file__).with_name("Naming_golden.json").read_text(encoding="utf-8")
)
GOLDEN: Dict[str, Dict[str, str]] = {
    name: dict(zip(_GOLDEN_FILE["functions"], outputs))
    for name, outputs in _GOLDEN_FILE["names"].items()
}


def test_the_golden_values_cover_the_tree_and_the_edge_cases():
    assert tuple(_GOLDEN_FILE["functions"]) == FUNCS
    for name in (
        "",
        "_private",
        "HTTPClient",
        "oauth2_provider",
        "straße",
        "x509_consumer",
        "local_ai_gguf",
        "meta_sdk_ts",
        "BLL_Providers",
    ):
        assert name in GOLDEN, name
    assert len(GOLDEN) > 1000


@pytest.mark.parametrize("func", FUNCS)
def test_naming_matches_the_golden_values(func):
    convert = getattr(Naming, func)
    wrong = {
        name: (convert(name), outputs[func])
        for name, outputs in GOLDEN.items()
        if convert(name) != outputs[func]
    }
    assert not wrong, wrong


@pytest.mark.parametrize(
    ("func", "name", "expected"),
    [
        ("snakecase", "HTTPClient", "h_t_t_p_client"),
        ("snakecase", "Already_Pascal", "already__pascal"),
        ("camelcase", "oauth2_Provider", "oauth2_Provider"),
        ("camelcase", "oauth2_provider", "oauth2Provider"),
        ("pascalcase", "_private", "_private"),
        ("pascalcase", "", ""),
        ("titlecase", "local_ai_gguf", "Local Ai Gguf"),
        ("spinalcase", "PascalCaseName", "pascal-case-name"),
        ("camelcase", "a-b", ""),
        ("pascalcase", "a b", ""),
        ("snakecase", "a b", "a_b"),
        ("titlecase", "-", " "),
    ],
)
def test_the_quirks_are_ported_not_fixed(func, name, expected):
    assert getattr(Naming, func)(name) == expected
    assert GOLDEN[name][func] == expected


@pytest.mark.parametrize("func", FUNCS)
def test_naming_matches_stringcase_where_it_is_installed(func):
    """The golden values' source, checked live while stringcase is
    still installed; skipped once it is removed."""
    stringcase = pytest.importorskip("stringcase")
    reference = getattr(stringcase, func)
    convert = getattr(Naming, func)
    wrong = {
        n: (convert(n), reference(n)) for n in GOLDEN if convert(n) != reference(n)
    }
    assert not wrong, wrong

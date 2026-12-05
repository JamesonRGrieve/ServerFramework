# SPDX-License-Identifier: AGPL-3.0-or-later
"""No Python source holds an invisible character literally.

Bidirectional controls can make code read differently from how it runs
(Trojan Source, CVE-2021-42574), and zero-width characters and a stray
byte-order mark hide in review. A test payload or a stripped BOM spells
them as escapes (``"\\u202e"``, ``"\\ufeff"``), which reviewers can see.
"""

import re
from pathlib import Path
from typing import List

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SOURCE_DIRS = ("src", "scripts")

# Bidirectional embeddings, overrides and isolates; zero-width space,
# non-joiner and joiner; the left-to-right and right-to-left marks; and the
# byte-order mark (a zero-width no-break space past a file's first byte).
INVISIBLE = re.compile("[\u202a-\u202e\u2066-\u2069\u200b-\u200f\ufeff]")


def offenders(source: str, name: str) -> List[str]:
    return [
        f"{name}:{number}: U+{ord(match.group()):04X}"
        for number, line in enumerate(source.splitlines(), start=1)
        for match in INVISIBLE.finditer(line)
    ]


def test_offenders_names_each_invisible_character() -> None:
    source = 'a = "x"\nb = "\u202e" + "\u200b"\n'
    assert offenders(source, "m.py") == ["m.py:2: U+202E", "m.py:2: U+200B"]
    assert offenders('a = "\\u202e"\n', "m.py") == []


def test_no_source_holds_an_invisible_character() -> None:
    found = [
        hit
        for directory in _SOURCE_DIRS
        for path in sorted((_REPO_ROOT / directory).rglob("*.py"))
        for hit in offenders(
            path.read_text(encoding="utf-8"), str(path.relative_to(_REPO_ROOT))
        )
    ]
    assert found == []

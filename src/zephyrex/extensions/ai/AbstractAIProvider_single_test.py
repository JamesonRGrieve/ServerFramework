# SPDX-License-Identifier: AGPL-3.0-or-later
"""The framework has one AI provider contract: ``ai/EXT_AI.AbstractAIProvider``.

A second class of the same name (the old Item 43 template,
``extensions/PRV_Abstract_AI.py``) was a contract no provider implemented;
two classes with one name send a provider author to the wrong one. This
test scans every source file and pins the single definition.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2]
HOME = SRC / "extensions" / "ai" / "EXT_AI.py"


def _definitions(name: str) -> list[Path]:
    found = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(
            isinstance(node, ast.ClassDef) and node.name == name
            for node in ast.walk(tree)
        ):
            found.append(path)
    return found


def test_the_scan_reaches_the_ai_contract():
    # Positive control: the walk sees the real contract, so an empty
    # result below can't pass by scanning nothing.
    assert HOME in _definitions("AbstractAIProvider")


def test_there_is_one_abstract_ai_provider_and_it_is_ext_ai():
    assert _definitions("AbstractAIProvider") == [HOME]

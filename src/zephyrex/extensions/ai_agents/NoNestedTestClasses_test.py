# SPDX-License-Identifier: AGPL-3.0-or-later
"""No test class in SF AI's extensions imports another test class into its
body.

pytest collects a ``Test*`` class nested in a test class, so a parent test
class imported inside a class body (to name it as a ``ParentEntity``) ran
that whole suite again inside the importing module, once per class that
imported it. EP_AI_Agents_test did so twice with core's
TestAbilityEndpoints, the likely cause of that module's memory creep
(1.4 GB measured by SF Tests). Import it at module level under a name pytest
does not collect, as the module already does for its other parents."""

import ast
from pathlib import Path
from typing import List

EXTENSIONS = Path(__file__).resolve().parents[1]
SLICE = (
    "ai_agents",
    "ai_chains",
    "ai_memories",
    "ai_prompts",
    "ai_tuning",
    "local_ai",
    "local_ai_torch",
    "mcp_client",
)


def nested_test_imports(source: str) -> List[str]:
    """``Class.Name`` for each Test* name imported inside a class body."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                for alias in statement.names:
                    bound = alias.asname or alias.name.rsplit(".", 1)[-1]
                    if bound.startswith("Test"):
                        found.append(f"{node.name}.{bound}")
    return found


def test_the_check_sees_a_nested_import():
    source = "class TestA:\n    from x import TestB\n"
    assert nested_test_imports(source) == ["TestA.TestB"]
    assert nested_test_imports("from x import TestB as B\n") == []


def test_no_test_class_imports_a_test_class_into_its_body():
    found = {
        f"{path.relative_to(EXTENSIONS)}: {name}"
        for folder in SLICE
        for path in sorted((EXTENSIONS / folder).glob("*_test.py"))
        for name in nested_test_imports(path.read_text(encoding="utf-8"))
    }
    assert found == set()

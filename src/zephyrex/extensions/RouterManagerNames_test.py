# SPDX-License-Identifier: AGPL-3.0-or-later
"""No two extensions' routed managers share a class name.

The app keys each manager's router by the manager's class name
(``pydantic2.fastapi.router.generate_routers_from_model_registry``), so of
two managers with one name in an app that loads both extensions, the router
built last replaces the other: that extension's whole REST surface is gone,
without an error. saml_consumer's and saml_provider's
``SamlIdentityProviderManager`` did this.
"""

import ast
from collections import defaultdict
from pathlib import Path
from typing import Dict, List

EXTENSIONS = Path(__file__).resolve().parent


def _is_routed(cls: ast.ClassDef) -> bool:
    return any(ast.unparse(base).split(".")[-1] == "RouterMixin" for base in cls.bases)


def routed_managers() -> Dict[str, List[str]]:
    """Each routed manager class name, with the files that define it."""
    found: Dict[str, List[str]] = defaultdict(list)
    for path in sorted(EXTENSIONS.rglob("*.py")):
        if path.name.endswith("_test.py") or "migrations" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and _is_routed(node):
                found[node.name].append(str(path.relative_to(EXTENSIONS)))
    return found


def test_the_scan_sees_routed_managers():
    assert "UserX509LinkManager" in routed_managers()


def test_routed_manager_names_are_unique():
    shared = {
        name: files for name, files in routed_managers().items() if len(files) > 1
    }
    assert not shared, (
        "routers are keyed by manager class name, so one of these replaces "
        f"the other in an app that loads both: {shared}"
    )

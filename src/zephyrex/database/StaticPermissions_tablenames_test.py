# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every table StaticPermissions names is a table the app has.

The permission filter branches on table names (``__tablename__ == "teams"``)
and exempts tables by name (``not in ["invitations", ...]``). A misspelled
name matches no table, so its branch never runs and nothing says so: the
invitee rules were written for "Invitees" while the table is "invitees",
and every one of them was dead. This collects each name StaticPermissions
compares a ``__tablename__`` with, as a literal or a module constant, and
fails naming any the app's metadata does not hold."""

import ast
import inspect
from typing import Any, Dict, List, Set, Tuple

from zephyrex.database import StaticPermissions


def _compared_names() -> Dict[str, List[int]]:
    """``{table name: [lines]}`` for each name a ``__tablename__`` is
    compared with in StaticPermissions."""
    tree = ast.parse(inspect.getsource(StaticPermissions))
    constants = {
        name: value
        for name, value in vars(StaticPermissions).items()
        if name.isupper() and isinstance(value, str)
    }

    def is_tablename(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == "__tablename__":
            return True
        return (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", "") == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "__tablename__"
        )

    def names(node: ast.AST) -> List[str]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [node.value]
        if isinstance(node, ast.Name) and node.id in constants:
            return [constants[node.id]]
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return [n for element in node.elts for n in names(element)]
        return []

    found: Dict[str, List[int]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and is_tablename(node.left):
            for comparator in node.comparators:
                for name in names(comparator):
                    found.setdefault(name, []).append(node.lineno)
    return found


def test_the_collector_finds_the_names_it_must() -> None:
    names = _compared_names()

    # The constants, the literals and the exemption lists all count.
    assert {"users", "roles", "teams", "invitations"} <= set(names)


def test_every_table_the_permission_filter_names_exists(server: Any) -> None:
    tables: Set[str] = set(
        server.app.state.model_registry.DB.manager.Base.metadata.tables
    )
    missing: List[Tuple[str, List[int]]] = [
        (name, lines)
        for name, lines in sorted(_compared_names().items())
        if name not in tables
    ]

    assert missing == [], (
        "StaticPermissions names tables the app does not have "
        "(misspelled, so their branches never run): "
        + "; ".join(f"{name!r} at lines {lines}" for name, lines in missing)
    )

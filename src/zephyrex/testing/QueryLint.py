# SPDX-License-Identifier: AGPL-3.0-or-later
"""A static check for the three ways rpg-ai (2026-12-10) read more than it used.

It reads source, never runs it, so it catches a pattern before any data
grows behind it:

- ``whole-table``: ``Manager.list()`` with no argument at all, a read of
  every row the requester can see.
- ``python-filter``: a comprehension or loop over ``.list(...)`` that keeps
  rows by comparing one of the row's attributes (``t.name == x``,
  ``stat_name(t.name) == x``): a filter the database could apply, applied
  after every row came back.
- ``per-item``: ``.list(...)`` inside a loop, with a criterion taken from
  the loop's variable: one query per item, where one ``.in_()`` read or
  ``per_partition`` would do.

It cannot tell a manager's ``list`` from any other object's, nor whether a
Python condition could be SQL. A finding that is fine says why on its line,
``# query-lint: <reason>``, and is not reported.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, List, Optional, Set

SUPPRESS = "# query-lint:"


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    rule: str
    message: str

    @property
    def key(self) -> str:
        """``path:rule:line``, as a baseline names it."""
        return f"{self.path}:{self.rule}:{self.line}"

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.message}"


def _list_call(node: ast.AST) -> Optional[ast.Call]:
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "list"
    ):
        return node
    return None


def _names(node: ast.AST) -> Set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _compares_attribute_of(condition: ast.AST, row: Set[str]) -> bool:
    """Whether ``condition`` compares an attribute of a loop variable."""
    for node in ast.walk(condition):
        if not isinstance(node, ast.Compare):
            continue
        for side in [node.left, *node.comparators]:
            for part in ast.walk(side):
                if (
                    isinstance(part, ast.Attribute)
                    and isinstance(part.value, ast.Name)
                    and part.value.id in row
                ):
                    return True
    return False


def _receiver(call: ast.Call) -> str:
    try:
        return ast.unparse(call.func.value)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        return "?"


def _loop_filter(loop: ast.For | ast.AsyncFor) -> Optional[ast.AST]:
    """The condition a loop keeps rows by: a body that is one ``if``, or
    that starts ``if not …: continue``."""
    body = loop.body
    if len(body) == 1 and isinstance(body[0], ast.If) and not body[0].orelse:
        return body[0].test
    first = body[0] if body else None
    if (
        isinstance(first, ast.If)
        and len(first.body) == 1
        and isinstance(first.body[0], ast.Continue)
    ):
        return first.test
    return None


def lint_source(source: str, path: str) -> List[Finding]:
    """The findings in one module's ``source``."""
    tree = ast.parse(source)
    lines = source.splitlines()
    found: List[Finding] = []

    def add(node: ast.AST, rule: str, message: str) -> None:
        line = getattr(node, "lineno", 0)
        end = getattr(node, "end_lineno", line) or line
        if any(SUPPRESS in lines[n - 1] for n in range(line, end + 1)):
            return
        found.append(Finding(path, line, rule, message))

    for node in ast.walk(tree):
        call = _list_call(node)
        if call is not None and not call.args and not call.keywords:
            add(
                call,
                "whole-table",
                f"{_receiver(call)}.list() reads every row: say which rows "
                f"(keyword criteria or filters=), or page with limit",
            )
        if isinstance(
            node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            for generator in node.generators:
                listed = _list_call(generator.iter)
                row = _names(generator.target)
                if listed is not None and any(
                    _compares_attribute_of(cond, row) for cond in generator.ifs
                ):
                    add(
                        node,
                        "python-filter",
                        f"rows of {_receiver(listed)}.list(...) are filtered "
                        f"in Python by an attribute: put the condition in "
                        f"the list() call",
                    )
        if isinstance(node, (ast.For, ast.AsyncFor)):
            row = _names(node.target)
            listed = _list_call(node.iter)
            condition = _loop_filter(node)
            if (
                listed is not None
                and condition is not None
                and _compares_attribute_of(condition, row)
            ):
                add(
                    node,
                    "python-filter",
                    f"rows of {_receiver(listed)}.list(...) are filtered in "
                    f"Python by an attribute: put the condition in the "
                    f"list() call",
                )
            for statement in node.body:
                for inner in ast.walk(statement):
                    per_item = _list_call(inner)
                    if per_item is None:
                        continue
                    used: Set[str] = set()
                    for keyword in per_item.keywords:
                        used |= _names(keyword.value)
                    if used & row:
                        add(
                            per_item,
                            "per-item",
                            f"{_receiver(per_item)}.list(...) runs once per "
                            f"item of the loop: read them all at once "
                            f"(filters=[DB.<field>.in_(...)] or per_partition)",
                        )
    return found


def source_files(root: Path) -> Iterator[Path]:
    """The modules under ``root`` the check reads: not tests or migrations."""
    for path in sorted(root.rglob("*.py")):
        if path.name.endswith("_test.py") or "migrations" in path.parts:
            continue
        yield path


def lint_paths(paths: Iterable[Path], relative_to: Path) -> List[Finding]:
    found: List[Finding] = []
    for path in paths:
        found += lint_source(path.read_text(), str(path.relative_to(relative_to)))
    return found

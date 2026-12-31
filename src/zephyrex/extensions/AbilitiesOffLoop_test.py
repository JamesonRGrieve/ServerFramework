# SPDX-License-Identifier: AGPL-3.0-or-later
"""An ability that only reads and writes the database does it on a worker
thread. A worker serves every request on one event loop: an ``async def``
ability that awaits nothing holds all of them until its last query returns.

Abilities are coroutines by convention, since their callers await them. One
whose body calls only synchronous managers is a plain ``def`` under
``@off_loop``. ``IdentityOffLoop_test`` also reviews, in the identity
extensions, the abilities that do await something."""

import ast
from pathlib import Path
from typing import Iterator, Tuple, Union

import pytest

EXTENSIONS = Path(__file__).resolve().parent
Function = Union[ast.FunctionDef, ast.AsyncFunctionDef]
WAITS = (ast.Await, ast.AsyncFor, ast.AsyncWith)


def _is_ability(function: Function) -> bool:
    return any(
        ast.unparse(decorator).split("(")[0] == "ability"
        for decorator in function.decorator_list
    )


def _reads_records(function: Function) -> bool:
    """It acts for a user (so it works through their managers), or lists the
    extension's provider instances."""
    return any(arg.arg == "requester_id" for arg in function.args.args) or any(
        isinstance(node, ast.Attribute) and node.attr == "instances_of"
        for node in ast.walk(function)
    )


def holding_the_loop(source: str) -> Iterator[Tuple[int, str]]:
    """The line and name of each ability in ``source`` that works through
    the database and never waits, yet is a coroutine."""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.AsyncFunctionDef)
            and _is_ability(node)
            and _reads_records(node)
            and not any(isinstance(inner, WAITS) for inner in ast.walk(node))
        ):
            yield node.lineno, node.name


def test_no_ability_holds_the_event_loop_for_its_queries():
    found = [
        f"{path.relative_to(EXTENSIONS)}:{line} {name}"
        for path in sorted(EXTENSIONS.rglob("*.py"))
        if not path.name.endswith("_test.py")
        for line, name in holding_the_loop(path.read_text())
    ]
    assert not found, (
        "a plain def under @off_loop (zephyrex.lib.OffLoop) keeps these off "
        "the event loop:\n" + "\n".join(found)
    )


@pytest.mark.parametrize(
    "body, held",
    [
        ("async def a(cls, requester_id): return cls.rows(requester_id)", True),
        ("async def a(cls): return cls.instances_of()", True),
        ("async def a(cls, requester_id): return await cls.rows()", False),
        ("async def a(cls, data): return sum(data)", False),
        ("def a(cls, requester_id): return cls.rows(requester_id)", False),
    ],
)
def test_what_counts_as_holding_it(body, held):
    source = f"@classmethod\n@ability('a')\n{body}\n"
    assert bool(list(holding_the_loop(source))) is held

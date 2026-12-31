# SPDX-License-Identifier: AGPL-3.0-or-later
"""An ability that only reads and writes the database does it on a worker
thread. A worker serves every request on one event loop: an ``async def``
ability that awaits nothing holds all of them until its last query returns.

Abilities are coroutines by convention, since their callers await them. One
whose body calls only synchronous managers is a plain ``def`` under
``@off_loop``. A coroutine that does await something (a provider, a stream)
makes its synchronous reads and writes through ``call_off_loop``, or
``keep_off_loop`` for the record of what a provider has already done.
``blocking_calls`` finds, in every coroutine method of an extension's
classes, the ones it still makes on the loop itself: directly, or through a
synchronous method of its own class. It does not follow calls into other
classes or modules. ``IdentityOffLoop_test`` also has each coroutine of the
identity extensions read by hand."""

import ast
from pathlib import Path
from typing import Dict, FrozenSet, Iterator, List, Set, Tuple, Union

import pytest

EXTENSIONS = Path(__file__).resolve().parent
Function = Union[ast.FunctionDef, ast.AsyncFunctionDef]
WAITS = (ast.Await, ast.AsyncFor, ast.AsyncWith)


FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)

# What opens a manager for someone, and what reads or writes rows directly.
OPENERS = {"as_requester", "as_root", "as_system", "for_requester", "instances_of"}
ROW_CALLS = {"live_rows", "create_as", "root_update", "root_delete"}
# A manager's own generic operations.
OPERATIONS = {"get", "list", "create", "update", "delete", "search"}

# Coroutine methods still to fix, as "<extension> <Class>.<method>". Only
# ever shortened.
PENDING: FrozenSet[str] = frozenset(
    {
        # These choose the channel's main device from who is connected, which
        # only the loop changes: on a thread, two devices joining at once
        # could both become main. They need a lock for each channel first.
        "live_sync LiveSyncManager._stream",
        "live_sync LiveSyncManager.events_route",
        "live_sync LiveSyncManager.post_route",
    }
)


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


def _made_on_the_loop(function: Function) -> Iterator[ast.Call]:
    """The calls ``function`` makes itself: not those it awaits, nor those
    of a function or lambda it only defines."""
    waiting: List[ast.AST] = list(function.body)
    while waiting:
        node = waiting.pop()
        if isinstance(node, FUNCTIONS):
            continue
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            waiting.extend(ast.iter_child_nodes(node.value))
            continue
        if isinstance(node, ast.Call):
            yield node
        waiting.extend(ast.iter_child_nodes(node))


def _own_method(call: ast.Call) -> str:
    """The method ``call`` names on ``self`` or ``cls``, else ""."""
    target = call.func
    if (
        isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id in ("self", "cls")
    ):
        return target.attr
    return ""


def _reaches_rows(call: ast.Call, manager: bool) -> bool:
    target = call.func
    if isinstance(target, ast.Name):
        return target.id in ROW_CALLS or target.id.endswith("Manager")
    if not isinstance(target, ast.Attribute):
        return False
    return target.attr in OPENERS or (manager and _own_method(call) in OPERATIONS)


def blocking_calls(source: str) -> Iterator[Tuple[int, str, str]]:
    """The line, ``Class.method`` and text of each call a coroutine method
    in ``source`` makes on the event loop that reads or writes records."""
    for cls in ast.walk(ast.parse(source)):
        if not isinstance(cls, ast.ClassDef):
            continue
        manager = cls.name.endswith("Manager")
        coroutines = [m for m in cls.body if isinstance(m, ast.AsyncFunctionDef)]
        awaited = {m.name for m in coroutines}
        synchronous: Dict[str, ast.FunctionDef] = {}
        for method in cls.body:
            if isinstance(method, ast.FunctionDef):
                wrappers = {ast.unparse(d) for d in method.decorator_list}
                if "off_loop" in wrappers:
                    awaited.add(method.name)
                else:
                    synchronous[method.name] = method
        reading: Set[str] = set()

        def blocks(call: ast.Call) -> bool:
            own = _own_method(call)
            if own in awaited:
                return False
            return own in reading or _reaches_rows(call, manager)

        while True:
            more = {
                name
                for name, method in synchronous.items()
                if name not in reading
                and any(blocks(call) for call in _made_on_the_loop(method))
            }
            if not more:
                break
            reading |= more
        for method in coroutines:
            for call in _made_on_the_loop(method):
                if blocks(call):
                    yield call.lineno, f"{cls.name}.{method.name}", ast.unparse(call)


def test_no_coroutine_reads_or_writes_records_on_the_event_loop():
    found: Dict[str, str] = {}
    for path in sorted(EXTENSIONS.rglob("*.py")):
        if path.name.endswith("_test.py") or path.name == "conftest.py":
            continue
        where = path.relative_to(EXTENSIONS)
        for line, name, call in blocking_calls(path.read_text()):
            found[f"{where.parts[0]} {name}"] = f"{where}:{line} {name}: {call}"
    new = [text for key, text in found.items() if key not in PENDING]
    assert not new, (
        "call_off_loop (zephyrex.lib.OffLoop) keeps these off the event "
        "loop:\n" + "\n".join(new)
    )
    fixed = PENDING - found.keys()
    assert not fixed, f"no longer on the loop; drop from PENDING: {sorted(fixed)}"


@pytest.mark.parametrize(
    "body, blocking",
    [
        ("async def a(self): self.get(id=1)", True),
        ("async def a(self): self._rows()", True),
        ("async def a(self): OtherManager(requester_id=1)", True),
        ("async def a(self): await self._b(self._rows())", True),
        ("async def a(self): await call_off_loop(self._rows)", False),
        ("async def a(self): await call_off_loop(lambda: self._rows())", False),
        ("async def a(self): await self._b()", False),
        ("async def a(self): self._text()", False),
        ("def a(self): self._rows()", False),
    ],
)
def test_what_counts_as_a_blocking_call(body, blocking):
    source = (
        "class ThingManager:\n"
        "    def _rows(self): return self._read()\n"
        "    def _read(self): return live_rows(Thing)\n"
        "    def _text(self): return 'text'\n"
        "    async def _b(self, *args): await call_off_loop(self._rows)\n"
        f"    {body}\n"
    )
    assert bool(list(blocking_calls(source))) is blocking

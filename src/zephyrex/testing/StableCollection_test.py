# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every xdist worker collects the same tests.

Each worker collects the suite itself, and the run stops ("Different tests
were collected between gw1 and gw2") when the node ids differ. A parametrize
whose values or ids are drawn at import (``uuid4()``, ``random``, the clock)
gives every worker different ids, and took down a full run. This reads every
test module for that: a parametrize argument that calls such a source, or
names a module-level value assigned from one.
"""

import ast
from pathlib import Path
from typing import Dict, List, Optional, Set

_SRC = Path(__file__).resolve().parents[2]

# Calls whose result differs between two imports of the same module.
UNSTABLE = {
    "uuid1",
    "uuid4",
    "random",
    "randint",
    "randrange",
    "choice",
    "choices",
    "sample",
    "shuffle",
    "uniform",
    "token_hex",
    "token_urlsafe",
    "time",
    "time_ns",
    "monotonic",
    "perf_counter",
    "now",
    "utcnow",
    "today",
}
# Receivers that make one of those names unstable (``random.choice`` is,
# ``rng.choice`` on a seeded generator is not read).
SOURCES = {"uuid", "random", "secrets", "time", "datetime", "date", ""}


def _is_unstable_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in {"uuid1", "uuid4", "token_hex", "token_urlsafe"}
    if not isinstance(func, ast.Attribute):
        return False
    receiver = ast.unparse(func.value).split(".")[-1]
    if receiver.startswith("fake"):  # an unseeded Faker: any value it makes
        return True
    return func.attr in UNSTABLE and receiver in SOURCES


def _unstable_call(node: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call) and _is_unstable_call(call)
        for call in ast.walk(node)
    )


def _unstable_globals(tree: ast.Module) -> Set[str]:
    names: Set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            if _unstable_call(node.value) or any(
                isinstance(n, ast.Name) and n.id in names for n in ast.walk(node.value)
            ):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    names |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
    return names


def _is_parametrize(call: ast.Call) -> bool:
    return ast.unparse(call.func).endswith("mark.parametrize")


def _names_an_id(value: ast.AST, unstable: Set[str]) -> bool:
    """Whether ``value``, one parameter, becomes id text that can differ: pytest
    spells str, number and bool values into the id and names any other value
    by its argument and index, so only a scalar drawn at import matters."""
    if isinstance(value, ast.Name):
        return value.id in unstable
    if isinstance(value, ast.JoinedStr):
        return _unstable_call(value) or any(
            isinstance(n, ast.Name) and n.id in unstable for n in ast.walk(value)
        )
    if isinstance(value, ast.Call):
        if _is_unstable_call(value):
            return True
        name = ast.unparse(value.func)
        if name in {"str", "int", "float", "repr", "round"} or name.endswith(
            (".isoformat", ".hex", ".timestamp")
        ):
            return any(
                _names_an_id(arg, unstable) or _unstable_call(arg) for arg in value.args
            ) or (
                isinstance(value.func, ast.Attribute)
                and _unstable_call(value.func.value)
            )
    if isinstance(value, ast.BinOp):
        return _names_an_id(value.left, unstable) or _names_an_id(value.right, unstable)
    return False


def _parameters(values: Optional[ast.AST]) -> List[ast.AST]:
    """Each parameter set's values, past any pytest.param with its own id;
    none when the values are not a literal list or tuple (or not given)."""
    if not isinstance(values, (ast.List, ast.Tuple)):
        return []
    found: List[ast.AST] = []
    for entry in values.elts:
        if isinstance(entry, ast.Call) and ast.unparse(entry.func).endswith("param"):
            if any(k.arg == "id" for k in entry.keywords):
                continue
            found += entry.args
        elif isinstance(entry, ast.Tuple):
            found += entry.elts
        else:
            found.append(entry)
    return found


def unstable_parametrizes(source: str, name: str) -> List[str]:
    tree = ast.parse(source)
    unstable = _unstable_globals(tree)
    found: Dict[int, str] = {}
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and _is_parametrize(call)):
            continue
        keywords = {k.arg: k.value for k in call.keywords}
        values = call.args[1] if len(call.args) > 1 else keywords.get("argvalues")
        ids = call.args[3] if len(call.args) > 3 else keywords.get("ids")
        if ids is not None:
            hit = _unstable_call(ids) or any(
                isinstance(n, ast.Name) and n.id in unstable for n in ast.walk(ids)
            )
        else:
            hit = (isinstance(values, ast.Name) and values.id in unstable) or any(
                _names_an_id(value, unstable) for value in _parameters(values)
            )
        if hit:
            found[call.lineno] = f"{name}:{call.lineno}: {ast.unparse(call)[:100]}"
    return [found[line] for line in sorted(found)]


def test_unstable_parametrizes_reads_each_shape() -> None:
    source = (
        "import uuid, random, time\n"
        "import pytest\n"
        "from faker import Faker\n"
        "faker = Faker()\n"
        "IDS = [str(uuid.uuid4()) for _ in range(2)]\n"
        "STAMP = int(time.time())\n"
        "@pytest.mark.parametrize('x', IDS)\n"
        "def test_a(x): pass\n"
        "@pytest.mark.parametrize('x', [1, 2], ids=lambda v: str(random.random()))\n"
        "def test_b(x): pass\n"
        "@pytest.mark.parametrize('i, x', [(1, str(uuid.uuid4()))])\n"
        "def test_c(i, x): pass\n"
        "@pytest.mark.parametrize('x', [faker.email()])\n"
        "def test_d(x): pass\n"
        "@pytest.mark.parametrize('x', [STAMP - 60])\n"
        "def test_e(x): pass\n"
        "@pytest.mark.parametrize('x', [{'at': time.time()}, ('a', 1)])\n"
        "def test_f(x): pass\n"
        "@pytest.mark.parametrize('x', [str(uuid.uuid4())], ids=['fixed'])\n"
        "def test_g(x): pass\n"
        "@pytest.mark.parametrize('x', [pytest.param(uuid.uuid4().hex, id='p')])\n"
        "def test_h(x): pass\n"
        "FORGED_ID = str(uuid.uuid4())\n"
        "@pytest.mark.parametrize('f, v', [('id', FORGED_ID), ('n', 'x')])\n"
        "def test_i(f, v): pass\n"
    )
    # a-e and i put a value drawn at import into the id (i is the shape that
    # split SF Schema's workers: module-level str(uuid4()) names in tuples);
    # f-h do not (a dict is named by its index, and g and h name their ids).
    assert [hit.split(":")[1] for hit in unstable_parametrizes(source, "m")] == [
        "7",
        "9",
        "11",
        "13",
        "15",
        "24",
    ]


def test_every_worker_collects_the_same_tests() -> None:
    modules = sorted(_SRC.rglob("*_test.py"))
    assert len(modules) > 100
    found = [
        hit
        for path in modules
        for hit in unstable_parametrizes(
            path.read_text(encoding="utf-8"), str(path.relative_to(_SRC))
        )
    ]
    assert found == [], (
        "parametrize values or ids drawn at import differ between xdist "
        "workers; use fixed values:\n" + "\n".join(found)
    )

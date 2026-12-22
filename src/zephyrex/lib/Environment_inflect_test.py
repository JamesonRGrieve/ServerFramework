# SPDX-License-Identifier: AGPL-3.0-or-later
"""inflect imported without typeguard instrumentation (2026-12-05, B7).

inflect 7.x decorates 22 methods with typeguard 4.x's ``@typechecked``;
each decoration re-parsed inflect's whole module, 5.5 s of CPU in every
process. Environment now imports inflect with the decorator as an identity
function for that one import. These tests pin that the engine is
uninstrumented, that typeguard is left as it was, and that every name the
framework derives with inflect is unchanged (the pin was generated from
the code before the change)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

PIN = Path(__file__).with_name("Environment_inflect_pin.json")
SRC = Path(__file__).resolve().parents[2]
_MANAGER_CLASS = re.compile(r"^class (\w+Manager)\(", re.M)
_TYPEGUARD_NAMES = ("TypeCheckMemo", "check_argument_types", "check_return_type")


def _instrumented(function: Any) -> bool:
    code = getattr(function, "__code__", None)
    return code is not None and any(
        marker in name for name in code.co_names for marker in _TYPEGUARD_NAMES
    )


def manager_names() -> List[str]:
    """Every manager class the framework defines, found without importing."""
    names = set()
    for path in (SRC / "zephyrex").rglob("*.py"):
        if path.name.endswith("_test.py"):
            continue
        names.update(_MANAGER_CLASS.findall(path.read_text(encoding="utf-8")))
    return sorted(names)


def current_names() -> Dict[str, Dict[str, Any]]:
    """What each manager's resource name becomes through inflect."""
    from zephyrex.lib.Environment import inflection, plural_noun
    from zephyrex.pydantic2.util import manager_resource_name

    out: Dict[str, Dict[str, Any]] = {}
    for class_name in manager_names():
        resource = manager_resource_name(type(class_name, (), {})).lstrip("_")
        if not resource:
            continue
        plural = plural_noun(resource)
        out[class_name] = {
            "resource": resource,
            "plural_noun": plural,
            "plural": inflection.plural(resource),
            "singular_of_plural": inflection.singular_noun(plural),
            "a": inflection.a(resource.replace("_", " ")),
        }
    return out


def test_the_engine_is_not_instrumented():
    from zephyrex.lib.Environment import engine, inflection

    for name in ("plural", "plural_noun", "singular_noun", "a", "number_to_words"):
        assert not _instrumented(getattr(engine, name)), name
    assert inflection.plural("index") == "indices"


def test_the_detector_sees_real_instrumentation():
    """Negative control: a function typeguard instruments is detected."""
    typeguard = pytest.importorskip("typeguard")

    @typeguard.typechecked
    def sample(value: int) -> int:
        return value

    assert _instrumented(sample)


# The per-test hang guard (300 s) must sit above the probe's own limit,
# or a probe slowed by a loaded runner is failed as a hang before its
# timeout can speak (zxs-full-17).
_SCRIPT_TIMEOUT_SECONDS = 600


def _run_script(tmp_path: Path, code: str) -> "subprocess.CompletedProcess[str]":
    """Run ``code`` as a script file: typeguard instruments from source, and
    a ``python -c`` program has none (it would decline to check at all)."""
    script = tmp_path / "zx_inflect_probe.py"
    script.write_text(code, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        timeout=_SCRIPT_TIMEOUT_SECONDS,
        cwd=tmp_path,
    )


@pytest.mark.timeout(_SCRIPT_TIMEOUT_SECONDS + 60)
def test_typeguard_is_left_as_it_was(tmp_path):
    """A fresh process: the decorator is the original after the import, and
    still type-checks."""
    pytest.importorskip("typeguard")
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "import typeguard\n"
        "original = typeguard.typechecked\n"
        "import zephyrex.lib.Environment as E\n"
        "assert 'inflect' in sys.modules\n"
        "assert typeguard.typechecked is original\n"
        "@typeguard.typechecked\n"
        "def f(x: int) -> int:\n"
        "    return x\n"
        "try:\n"
        "    f('not an int')\n"
        "except typeguard.TypeCheckError:\n"
        "    print('checked')\n"
    ) % str(SRC)
    result = _run_script(tmp_path, code)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("checked")


@pytest.mark.timeout(_SCRIPT_TIMEOUT_SECONDS + 60)
def test_an_inflect_imported_earlier_is_used_as_it_is(tmp_path):
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "import inflect\n"
        "import zephyrex.lib.Environment as E\n"
        "assert E.engine is inflect.engine\n"
        "print('ok')\n"
    ) % str(SRC)
    result = _run_script(tmp_path, code)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("ok")


def test_every_manager_name_is_unchanged():
    pinned = json.loads(PIN.read_text(encoding="utf-8"))
    current = current_names()
    assert len(pinned) > 50, "the pin covers the framework's managers"
    changed = {
        name: (pinned[name], current.get(name))
        for name in pinned
        if current.get(name) != pinned[name]
    }
    assert changed == {}


if __name__ == "__main__":
    # Regenerates the pin; run once against the code before a change.
    print(json.dumps(current_names(), indent=1, sort_keys=True))

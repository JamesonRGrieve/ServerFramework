# SPDX-License-Identifier: AGPL-3.0-or-later
"""``zephyrex openapi`` writes the same bytes every time.

Two runs in fresh processes, with different hash seeds (so set and dict
orders that depend on hashing would differ), give byte-identical documents.
The document covers every in-framework extension and carries no
``servers`` entry."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from zephyrex.cli.OpenAPI import every_extension, render

SRC = Path(__file__).resolve().parents[2]


# All a process needs to start; nothing the test conftest sets (JWT_SECRET,
# FRAMEWORK_FERNET_KEY, ALLOW_PLAINTEXT_SECRETS, DATABASE_PATH, ...). The
# push gate runs the export from a bare shell: inheriting the suite's
# environment, the test passed while that run refused to boot (auth_mfa,
# for want of an encryption key).
_PROCESS_ONLY = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")


def _clean_environment(seed: str) -> Dict[str, str]:
    env = {name: os.environ[name] for name in _PROCESS_ONLY if name in os.environ}
    env["PYTHONHASHSEED"] = seed
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(SRC), os.environ.get("PYTHONPATH", "")])
    )
    return env


# Each export boots every extension in a fresh process. On a loaded runner
# (load 50-70 on four pinned cores) the two took past the default 300 s hang
# limit (zxs-full-16); the limit covers both, each with its own timeout.
_EXPORT_TIMEOUT_SECONDS = 600


def _export(tmp_path: Path, name: str, seed: str) -> bytes:
    """Run ``zephyrex openapi`` in a fresh process with a clean environment."""
    out = tmp_path / name
    env = _clean_environment(seed)
    done = subprocess.run(
        [sys.executable, "-m", "zephyrex", "openapi", "--out", str(out)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=_EXPORT_TIMEOUT_SECONDS,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return out.read_bytes()


def _first_difference(a: Any, b: Any, where: str = "$") -> Optional[str]:
    """Where two parsed documents first differ, and how."""
    if type(a) is not type(b):
        return f"{where}: {type(a).__name__} != {type(b).__name__}"
    if isinstance(a, dict):
        if list(a) != list(b):
            return f"{where}: keys {sorted(set(a) ^ set(b)) or list(a)} vs {list(b)}"
        for key in a:
            found = _first_difference(a[key], b[key], f"{where}.{key}")
            if found:
                return found
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{where}: {len(a)} items != {len(b)}"
        for index, (x, y) in enumerate(zip(a, b)):
            found = _first_difference(x, y, f"{where}[{index}]")
            if found:
                return found
        return None
    return None if a == b else f"{where}: {a!r} != {b!r}"


@pytest.mark.timeout(2 * _EXPORT_TIMEOUT_SECONDS + 60)
def test_two_runs_are_byte_identical(tmp_path: Path) -> None:
    first = _export(tmp_path, "first.json", "1")
    second = _export(tmp_path, "second.json", "2")
    assert first == second, _first_difference(json.loads(first), json.loads(second))
    document = json.loads(first)
    assert "servers" not in document
    assert document["paths"], "an empty document"
    # Every extension with routes is in it: one each of a few far apart.
    for path in (
        "/v1/agreements/{agreement_id}/confirm",
        "/v1/watch-lists/titles/{title_id}/want",
        "/v1/conversation/{conversation_id}/participants",
    ):
        assert path in document["paths"], path
    # Those that refuse to start without an encryption key started.
    for tail in ("/{mfa_method_id}/verify", "/link/callback"):
        assert any(p.endswith(tail) for p in document["paths"]), tail


def test_the_export_sets_up_nothing_outside_itself() -> None:
    """The boot's environment is the export's own: what it adds (a
    throwaway encryption key, migrations off) is gone afterwards, and it
    never allows plaintext secrets."""
    from unittest.mock import patch

    from zephyrex.cli.OpenAPI import _process_environment

    bare = {k: v for k, v in os.environ.items() if "FERNET" not in k}
    with patch.dict(os.environ, bare, clear=True):
        needed = _process_environment()
        assert needed["FRAMEWORK_FERNET_KEY"]
        assert "ALLOW_PLAINTEXT_SECRETS" not in needed
        assert (
            _process_environment()["FRAMEWORK_FERNET_KEY"]
            != needed["FRAMEWORK_FERNET_KEY"]
        ), "a throwaway key, not a fixed one"
    with patch.dict(os.environ, {"FRAMEWORK_FERNET_KEY": "the deployment's"}):
        assert "FRAMEWORK_FERNET_KEY" not in _process_environment()


def test_the_rendering_is_sorted_and_ends_in_a_newline() -> None:
    text = render({"b": 1, "a": {"d": 2, "c": 3}})
    assert text == '{\n  "a": {\n    "c": 3,\n    "d": 2\n  },\n  "b": 1\n}\n'


def test_every_extension_is_a_package_with_an_extension_class() -> None:
    names = every_extension()
    assert names == sorted(names)
    assert {"agreements", "media", "conversations"} <= set(names)
    assert not any(name.startswith("_") for name in names)

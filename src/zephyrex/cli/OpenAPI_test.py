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

from zephyrex.cli.OpenAPI import every_extension, render

SRC = Path(__file__).resolve().parents[2]


def _export(tmp_path: Path, name: str, seed: str) -> bytes:
    out = tmp_path / name
    env = {
        **os.environ,
        "PYTHONHASHSEED": seed,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(SRC), os.environ.get("PYTHONPATH", "")])
        ),
    }
    done = subprocess.run(
        [sys.executable, "-m", "zephyrex", "openapi", "--out", str(out)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    return out.read_bytes()


def test_two_runs_are_byte_identical(tmp_path: Path) -> None:
    first = _export(tmp_path, "first.json", "1")
    second = _export(tmp_path, "second.json", "2")
    assert first == second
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


def test_the_rendering_is_sorted_and_ends_in_a_newline() -> None:
    text = render({"b": 1, "a": {"d": 2, "c": 3}})
    assert text == '{\n  "a": {\n    "c": 3,\n    "d": 2\n  },\n  "b": 1\n}\n'


def test_every_extension_is_a_package_with_an_extension_class() -> None:
    names = every_extension()
    assert names == sorted(names)
    assert {"agreements", "media", "conversations"} <= set(names)
    assert not any(name.startswith("_") for name in names)

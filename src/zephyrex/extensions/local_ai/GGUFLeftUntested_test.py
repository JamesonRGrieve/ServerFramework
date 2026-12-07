# SPDX-License-Identifier: AGPL-3.0-or-later
"""GGUF is left untested unless asked for (operator, 2026-12-05: "Leave
GGUF untested"), however pytest is invoked.

A path named on pytest's command line is collected even past --ignore,
so a gate that names every extension folder ran llama.cpp's tests and a
worker died of SIGILL (main's sf-cli-118c). local_ai_gguf/conftest.py now
collects each module there as a skip, never imported, unless
ZEPHYREX_TEST_GGUF=1: here the folder is named outright, as that gate
named it, and nothing of llama.cpp is imported or collected."""

import os
import subprocess
import sys
from pathlib import Path

from zephyrex.extensions.local_ai.NativeProbe_test import (
    FORCE_UNAVAILABLE,
    PROBE_TIMEOUT_SECONDS,
    REPO_ROOT,
)

GGUF = Path(__file__).resolve().parents[1] / "local_ai_gguf"

# pytest in-process in a child, so the child can say afterwards whether
# anything imported llama.cpp or the GGUF extension (its conftest, the gate
# itself, is the one module there that loads).
COLLECT = """
import sys
import pytest
rc = pytest.main(sys.argv[1:])
loaded = sorted(
    name for name in sys.modules
    if name.split(".")[0] == "llama_cpp"
    or (".local_ai_gguf." in name and not name.endswith(".conftest"))
)
print("LOADED:", ",".join(loaded) or "nothing")
"""


def test_the_gguf_folder_named_outright_collects_only_skips():
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("ZEPHYREX_TEST_GGUF", FORCE_UNAVAILABLE)
    }
    done = subprocess.run(
        [
            sys.executable,
            "-c",
            COLLECT,
            "--collect-only",
            "-q",
            "-rs",
            "-o",
            "addopts=",
            "--import-mode=importlib",
            "-p",
            "no:cacheprovider",
            # Ignored and named, as main's gate did: the name wins.
            f"--ignore={GGUF}",
            str(GGUF),
        ],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT_SECONDS,
        check=False,
        cwd=REPO_ROOT,
        env=environment,
    )
    out = done.stdout + done.stderr
    assert "GGUF is left untested unless ZEPHYREX_TEST_GGUF=1" in out, out
    assert "EXT_Local_AI_GGUF_test.py::" not in out, out
    assert "LOADED: nothing" in out, out

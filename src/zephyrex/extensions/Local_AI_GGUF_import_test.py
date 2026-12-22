# SPDX-License-Identifier: AGPL-3.0-or-later
"""The GGUF extension imports without llama.cpp's bindings (2026-12-08).

``local_ai_gguf/GGUF.py`` imported ``llama_cpp`` at module level, so every
test or tool that imports the extension (the extension listings, dependency
and contract checks) failed with ``ModuleNotFoundError`` where
llama-cpp-python is absent, which is every runner venv since GGUF is left
untested (operator, 2026-12-05). The bindings are now imported on first use.
These tests live outside ``local_ai_gguf/``, whose own tests are collected
only with ZEPHYREX_TEST_GGUF=1."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2]
_PROBE_TIMEOUT_SECONDS = 300
# The per-test hang guard (300 s) must sit above the probe's own limit,
# or a probe slowed by a loaded runner is failed as a hang before its
# timeout can speak (zxs-full-17).
pytestmark = pytest.mark.timeout(_PROBE_TIMEOUT_SECONDS + 60)


def _run_without_llama_cpp(body: str) -> subprocess.CompletedProcess:
    """``body`` in a fresh interpreter where ``import llama_cpp`` fails."""
    script = "import sys\nsys.modules['llama_cpp'] = None\n" + textwrap.dedent(body)
    env = {**os.environ, "PYTHONPATH": str(_SRC)}
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=_PROBE_TIMEOUT_SECONDS,
    )


def test_the_extension_and_its_providers_import_without_llama_cpp():
    done = _run_without_llama_cpp("""
        import zephyrex.extensions.local_ai_gguf.EXT_Local_AI_GGUF
        import zephyrex.extensions.local_ai_gguf.GGUF
        import zephyrex.extensions.local_ai_gguf.PRV_GGUF_Chat
        import zephyrex.extensions.local_ai_gguf.PRV_GGUF_Embedding
        assert sys.modules["llama_cpp"] is None, "nothing imported the bindings"
        print("imported")
        """)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "imported"


def test_closing_a_value_that_is_no_model_needs_no_bindings():
    done = _run_without_llama_cpp("""
        from zephyrex.extensions.local_ai_gguf.GGUF import is_llama
        assert is_llama(object()) is False
        print("closed")
        """)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "closed"


def test_loading_a_model_without_the_bindings_says_so():
    """Negative control: the import is deferred, not dropped; a model load
    still needs llama.cpp and fails plainly without it."""
    done = _run_without_llama_cpp("""
        from zephyrex.extensions.local_ai_gguf.GGUF import llama_cpp
        try:
            llama_cpp()
        except ImportError:  # ModuleNotFoundError is one
            print("refused")
        """)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "refused"

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Skipping a local model format's tests where its native library can't run.

llama.cpp's and PyTorch's wheels carry machine code built for a processor;
on one that lacks an instruction they use, the process dies with SIGILL
("Illegal instruction"). Inside an xdist worker that is the worker gone and
the run hung, not a failed test. So before a format's test modules are
imported, a conftest probes the library in a child process (where a SIGILL
kills only the child), once per worker, the answer kept in pytest's cache
for this host and library version, and a module whose library cannot run is
collected as one skip that says why. A probe that ran out of time says
nothing about the library (a slow disk does it): its modules are collected
as an error, so their tests are never left out of a green run.

The helpers live in this module (a test module, so they ship with the tests
only); ``local_ai_gguf/conftest.py`` and ``local_ai_torch/conftest.py`` use
them."""

import os
import platform
import signal
import subprocess
import sys
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

# A probe imports a large library (torch takes seconds) and may run a tiny
# model; on a loaded runner give it ample time. Past it the modules are not
# imported (a hang is as fatal to the run as a crash) and the run fails.
PROBE_TIMEOUT_SECONDS = 300
CACHE_PREFIX = "zephyrex/native-probe"
TIMED_OUT = "timed out"
# Comma-separated libraries to treat as unable to run, unprobed: how a test
# (or a machine known to lack them) forces the skip.
FORCE_UNAVAILABLE = "ZEPHYREX_NATIVE_UNAVAILABLE"
REPO_ROOT = Path(__file__).resolve().parents[4]
_answers: Dict[str, Optional[str]] = {}


def _version(distribution: str) -> str:
    try:
        return metadata.version(distribution)
    except metadata.PackageNotFoundError:
        return "absent"


def _died_of(returncode: int) -> str:
    if returncode < 0:
        try:
            return f"died of {signal.Signals(-returncode).name}"
        except ValueError:
            return f"died of signal {-returncode}"
    return f"exited {returncode}"


def run_probe(code: str, args: Sequence[str] = ()) -> Optional[str]:
    """Run ``code`` in a fresh interpreter: None when it succeeds, else why
    it did not (the signal it died of, or the end of what it printed)."""
    try:
        done = subprocess.run(
            [sys.executable, "-c", code, *args],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"{TIMED_OUT} after {PROBE_TIMEOUT_SECONDS} s"
    if done.returncode == 0:
        return None
    tail = (done.stderr or done.stdout or "").strip().splitlines()[-1:]
    return _died_of(done.returncode) + (f": {tail[0]}" if tail else "")


def native_unavailable(
    config: Any, library: str, distribution: str, code: str, args: Sequence[str] = ()
) -> Optional[str]:
    """Why ``library`` can't run here (None when it can): the probe's
    answer, asked once per process and kept in pytest's cache for this
    host, interpreter and library version."""
    forced = {n.strip() for n in os.environ.get(FORCE_UNAVAILABLE, "").split(",")}
    if library in forced:
        return f"forced by {FORCE_UNAVAILABLE}"
    if library in _answers:
        return _answers[library]
    key = "/".join(
        (
            CACHE_PREFIX,
            library,
            platform.node() or "host",
            platform.machine() or "machine",
            platform.python_version(),
            _version(distribution),
            # A probe that also ran a model is a different question.
            "with-args" if args else "bare",
        )
    )
    cache = getattr(config, "cache", None)
    known = cache.get(key, None) if cache is not None else None
    if isinstance(known, dict) and "reason" in known:
        reason: Optional[str] = known["reason"]
    else:
        reason = run_probe(code, args)
        # A timeout may be the machine's load, not the library: asked again
        # next run rather than kept.
        if cache is not None and not (reason or "").startswith(TIMED_OUT):
            cache.set(key, {"reason": reason})
    _answers[library] = reason
    return reason


class SkippedModule(pytest.Module):
    """A test module collected as one skip, never imported."""

    reason: str = ""

    def collect(self) -> List[Any]:
        pytest.skip(self.reason, allow_module_level=True)


class UnansweredModule(pytest.Module):
    """A test module whose library's probe timed out: an error, never
    imported."""

    reason: str = ""

    def collect(self) -> List[Any]:
        raise self.CollectError(self.reason)


def skipping_module(parent: Any, module_path: Path, reason: str) -> SkippedModule:
    module = SkippedModule.from_parent(parent, path=module_path)
    module.reason = reason
    return module


def gate_modules(
    module_path: Path, parent: Any, library: str, unavailable: Optional[str]
) -> Optional[pytest.Module]:
    """For ``pytest_pycollect_makemodule``: a test module collected as a
    skip when ``library`` can't run here, as an error when its probe timed
    out, else None (collected as usual)."""
    if unavailable is None or not module_path.name.endswith("_test.py"):
        return None
    if unavailable.startswith(TIMED_OUT):
        unanswered = UnansweredModule.from_parent(parent, path=module_path)
        unanswered.reason = (
            f"whether {library} can run here is unknown: its probe "
            f"{unavailable}. Run these tests again."
        )
        return unanswered
    return skipping_module(
        parent, module_path, f"{library} cannot run on this machine ({unavailable})"
    )


class TestProbe:
    def test_a_probe_that_runs_is_none(self):
        assert run_probe("pass") is None

    def test_an_illegal_instruction_names_the_signal(self):
        died = run_probe("import os, signal; os.kill(os.getpid(), signal.SIGILL)")
        assert died is not None and died.startswith("died of SIGILL")

    def test_a_failed_import_says_what_failed(self):
        died = run_probe("import zephyrex_no_such_native_library")
        assert died is not None and died.startswith("exited 1")
        assert "zephyrex_no_such_native_library" in died

    def test_the_answer_is_asked_once(self, monkeypatch):
        asked: List[str] = []

        def probe(code: str, args: Sequence[str] = ()) -> Optional[str]:
            asked.append(code)
            return "died of SIGILL"

        monkeypatch.setattr(sys.modules[__name__], "run_probe", probe)
        monkeypatch.setattr(sys.modules[__name__], "_answers", {})
        for _ in range(3):
            assert native_unavailable(None, "probe", "absent", "x") == "died of SIGILL"
        assert asked == ["x"]

    def test_the_cache_answers_without_probing(self, monkeypatch):
        class Cache:
            def __init__(self) -> None:
                self.kept: Dict[str, Any] = {}

            def get(self, key: str, default: Any) -> Any:
                return self.kept.get(key, default)

            def set(self, key: str, value: Any) -> None:
                self.kept[key] = value

        class Config:
            cache = Cache()

        monkeypatch.setattr(sys.modules[__name__], "_answers", {})
        assert native_unavailable(Config, "probe", "absent", "pass") is None
        monkeypatch.setattr(sys.modules[__name__], "_answers", {})
        monkeypatch.setattr(
            sys.modules[__name__], "run_probe", lambda *_: pytest.fail("probed")
        )
        assert native_unavailable(Config, "probe", "absent", "pass") is None


def _run_pytest(
    directory: Path, unavailable: Optional[str]
) -> "subprocess.CompletedProcess[str]":
    """pytest over ``directory``, in a child, its modules gated as a
    format's conftest gates them with the probe's answer ``unavailable``."""
    (directory / "pytest.ini").write_text("[pytest]\n")
    (directory / "conftest.py").write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "from NativeProbe_test import gate_modules\n\n"
        "def pytest_pycollect_makemodule(module_path, parent):\n"
        f"    return gate_modules(module_path, parent, 'llama.cpp', {unavailable!r})\n"
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:xdist",
            "-p",
            "no:cacheprovider",
            "-rs",
            str(directory),
        ],
        capture_output=True,
        text=True,
        timeout=PROBE_TIMEOUT_SECONDS,
        check=False,
        cwd=directory,
    )


class TestGate:
    """With the probe forced to fail, a format's modules skip, saying why,
    and are never imported (a module that would crash on import is safe)."""

    def test_a_module_skips_with_the_reason(self, tmp_path):
        (tmp_path / "crash_test.py").write_text(
            "import os, signal\n"
            "os.kill(os.getpid(), signal.SIGILL)\n\n"
            "def test_never():\n    pass\n"
        )
        done = _run_pytest(tmp_path, "died of SIGILL")
        # 5: nothing collected but the skip, as for a whole gated format.
        assert done.returncode == 5, done.stdout + done.stderr
        assert "1 skipped" in done.stdout
        assert "llama.cpp cannot run on this machine (died of SIGILL)" in done.stdout

    def test_a_probe_that_timed_out_is_an_error(self, tmp_path):
        (tmp_path / "crash_test.py").write_text(
            "import os, signal\n"
            "os.kill(os.getpid(), signal.SIGILL)\n\n"
            "def test_never():\n    pass\n"
        )
        done = _run_pytest(tmp_path, f"{TIMED_OUT} after 300 s")
        # 2: interrupted by a collection error, not a green run.
        assert done.returncode == 2, done.stdout + done.stderr
        assert "1 error" in done.stdout
        assert "whether llama.cpp can run here is unknown" in done.stdout

    def test_a_usable_library_collects_as_usual(self, tmp_path):
        (tmp_path / "fine_test.py").write_text("def test_runs():\n    pass\n")
        done = _run_pytest(tmp_path, None)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "1 passed" in done.stdout


class TestFormats:
    """The real formats' conftests gate their modules: forced unavailable,
    llama.cpp's and PyTorch's test modules are collected as skips, never
    imported."""

    def test_forced_unavailable_formats_skip_their_modules(self):
        extensions = Path(__file__).resolve().parents[1]
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "-rs",
                "-o",
                "addopts=",
                "--import-mode=importlib",
                "-p",
                "no:cacheprovider",
                str(extensions / "local_ai_gguf"),
                str(extensions / "local_ai_torch"),
            ],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            cwd=REPO_ROOT,
            # GGUF opted in, so its probe gate is the one exercised.
            env={
                **os.environ,
                FORCE_UNAVAILABLE: "llama.cpp,PyTorch",
                "ZEPHYREX_TEST_GGUF": "1",
            },
        )
        out = done.stdout + done.stderr
        # Collect-only says "2 skipped" or, under some plugins, "no tests
        # collected" with the two skips listed: the two reasons are the check.
        assert out.count("cannot run on this machine (forced by") == 2, out
        assert "llama.cpp cannot run on this machine (forced by" in out, out
        assert "PyTorch cannot run on this machine (forced by" in out, out
        assert "EXT_Local_AI_GGUF_test.py::" not in out, out
        assert "EXT_Local_AI_Torch_test.py::" not in out, out

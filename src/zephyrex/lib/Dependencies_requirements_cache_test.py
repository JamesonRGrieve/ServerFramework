# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every extension class builds a ``Dependencies`` at import, and each one
read and parsed requirements.txt again (143 call sites; 2026-12-04). The
parse is now cached by path and modification time; what is parsed, where it
is looked for and what is warned are unchanged."""

from __future__ import annotations

import builtins
import os
from pathlib import Path
from typing import Any, List

import pytest

from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency

REQUIREMENTS = """\
# a comment
fastapi>=0.100  # trailing comment
pydantic==2.5.0
some-package~=1.2
plainpkg

"""

EXPECTED = {
    "fastapi": ">=0.100",
    "pydantic": "==2.5.0",
    "some-package": "~=1.2",
    "plainpkg": None,
}


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Every open() of a requirements.txt, by path."""
    opened: List[str] = []
    real_open = builtins.open

    def counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if str(file).endswith("requirements.txt"):
            opened.append(os.path.abspath(str(file)))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)
    return opened


def _write(directory: Path, text: str = REQUIREMENTS) -> Path:
    path = directory / "requirements.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _deps() -> Dependencies:
    return Dependencies(
        [PIP_Dependency(name="pydantic", friendly_name="Pydantic", semver=">=2.0")]
    )


def test_parsed_contents_are_unchanged(tmp_path, monkeypatch):
    _write(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert _deps()._parse_requirements_txt() == EXPECTED


def test_found_in_a_parent_directory(tmp_path, monkeypatch):
    _write(tmp_path)
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert _deps()._parse_requirements_txt() == EXPECTED


def test_not_found_three_levels_up(tmp_path, monkeypatch):
    _write(tmp_path)
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert _deps()._parse_requirements_txt() == {}


def test_read_once_for_many_dependency_lists(tmp_path, monkeypatch, reads):
    # A unique directory, so no earlier test's cached parse applies.
    _write(tmp_path)
    monkeypatch.chdir(tmp_path)
    for _ in range(25):
        _deps()
    assert len(reads) == 1, reads


def test_a_changed_file_is_read_again(tmp_path, monkeypatch, reads):
    path = _write(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert _deps()._parse_requirements_txt()["pydantic"] == "==2.5.0"
    path.write_text("pydantic==2.6.0\n", encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert _deps()._parse_requirements_txt() == {"pydantic": "==2.6.0"}
    assert len(reads) == 2


def test_a_cached_result_cannot_be_changed_by_a_caller(tmp_path, monkeypatch):
    _write(tmp_path)
    monkeypatch.chdir(tmp_path)
    first = _deps()._parse_requirements_txt()
    first["pydantic"] = "tampered"
    assert _deps()._parse_requirements_txt()["pydantic"] == "==2.5.0"


class _Recorder:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(message % args if args else message)

    def debug(self, *args: Any, **kwargs: Any) -> None:
        pass


def test_each_list_still_warns(tmp_path, monkeypatch):
    """Validation (and its warnings) still runs per Dependencies."""
    from zephyrex.lib import Dependencies as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "logger", recorder)
    _write(tmp_path, "pydantic\n")
    monkeypatch.chdir(tmp_path)
    for _ in range(3):
        _deps()
    assert len([w for w in recorder.warnings if "pydantic" in w]) == 3


def test_a_version_conflict_warns_and_never_raises(tmp_path, monkeypatch):
    """A conflict with requirements.txt used to raise inside a try that
    swallowed it to a debug line: silent. It now warns, naming the package,
    both ranges and the installed version."""
    from importlib.metadata import version

    from zephyrex.lib import Dependencies as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "logger", recorder)
    _write(tmp_path, "pydantic==1.0.0\n")
    monkeypatch.chdir(tmp_path)
    Dependencies(
        [PIP_Dependency(name="pydantic", friendly_name="Pydantic", semver=">=2.0")]
    )
    conflicts = [w for w in recorder.warnings if "conflict" in w.lower()]
    assert len(conflicts) == 1, recorder.warnings
    assert "pydantic" in conflicts[0]
    assert ">=2.0" in conflicts[0]
    assert "==1.0.0" in conflicts[0]
    assert version("pydantic") in conflicts[0]


def test_compatible_ranges_do_not_warn_of_a_conflict(tmp_path, monkeypatch):
    from zephyrex.lib import Dependencies as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "logger", recorder)
    _write(tmp_path, "pydantic==2.5.0\n")
    monkeypatch.chdir(tmp_path)
    Dependencies(
        [PIP_Dependency(name="pydantic", friendly_name="Pydantic", semver=">=2.0")]
    )
    assert not [w for w in recorder.warnings if "conflict" in w.lower()]


def test_an_uninstalled_package_is_named_so(tmp_path, monkeypatch):
    from zephyrex.lib import Dependencies as module

    recorder = _Recorder()
    monkeypatch.setattr(module, "logger", recorder)
    _write(tmp_path, "no-such-package-zx==1.0.0\n")
    monkeypatch.chdir(tmp_path)
    Dependencies(
        [
            PIP_Dependency(
                name="no-such-package-zx", friendly_name="None", semver="==2.0.0"
            )
        ]
    )
    (conflict,) = [w for w in recorder.warnings if "conflict" in w.lower()]
    assert "not installed" in conflict

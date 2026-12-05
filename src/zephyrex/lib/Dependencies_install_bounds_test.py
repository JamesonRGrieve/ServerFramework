# SPDX-License-Identifier: AGPL-3.0-or-later
"""Package installs (``INSTALL_EXTENSION_DEPS=true``) never wait forever
(2026-12-04, bandit triage): no package-manager command had a timeout, and
the sudo probe ignored its exit code, so a password-protected sudo was
taken as usable and ``sudo apt-get`` then waited at a password prompt."""

from __future__ import annotations

import ast
import inspect
import subprocess
from typing import Any, List
from unittest.mock import patch

from zephyrex.lib import Dependencies as module
from zephyrex.lib.Dependencies import (
    APTPackageManager,
    SYS_Dependency,
    SystemPackageMapping,
)


def test_every_subprocess_call_is_bounded():
    tree = ast.parse(inspect.getsource(module))
    unbounded = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
        and not any(k.arg == "timeout" for k in node.keywords)
    ]
    assert unbounded == []


class _Recorder:
    def __init__(self, sudo_returncode: int) -> None:
        self.sudo_returncode = sudo_returncode
        self.calls: List[List[str]] = []

    def __call__(self, cmd: List[str], *args: Any, **kwargs: Any) -> Any:
        self.calls.append(list(cmd))
        code = self.sudo_returncode if cmd[:3] == ["sudo", "-n", "true"] else 0
        return subprocess.CompletedProcess(cmd, code, "", "")


def _deps() -> List[SYS_Dependency]:
    return [
        SYS_Dependency(
            name="zx-test-pkg",
            friendly_name="Test",
            package_mappings=[
                SystemPackageMapping(manager="apt", package_name="zx-test-pkg")
            ],
        )
    ]


def _install(sudo_returncode: int) -> tuple[_Recorder, dict]:
    recorder = _Recorder(sudo_returncode)
    with (
        patch.object(module.subprocess, "run", recorder),
        patch.object(
            module, "check_system_dependencies", return_value={"zx-test-pkg": False}
        ),
    ):
        result = module._install_apt_dependencies(_deps(), only_missing=True)
    return recorder, result


def test_a_sudo_that_wants_a_password_installs_nothing():
    recorder, result = _install(sudo_returncode=1)
    assert [c for c in recorder.calls if "apt-get" in c] == []
    assert result == {"zx-test-pkg": False}


def test_passwordless_sudo_installs_without_prompting():
    recorder, result = _install(sudo_returncode=0)
    apt = [c for c in recorder.calls if "apt-get" in c]
    assert apt, recorder.calls
    assert all(c[:2] == ["sudo", "-n"] for c in apt)
    assert result == {"zx-test-pkg": True}


def test_package_manager_sudo_never_prompts():
    with patch.object(module, "execute_command", return_value=(True, "", "")) as run:
        APTPackageManager._execute("install", "zx-test-pkg", sudo=True)
    command = run.call_args.args[0]
    assert command[:2] == ["sudo", "-n"]


def test_a_timed_out_command_reports_failure():
    def hang(cmd: List[str], *args: Any, **kwargs: Any) -> Any:
        assert kwargs.get("timeout"), "no timeout passed"
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    with patch.object(module.subprocess, "run", hang):
        ok, _, _ = module.execute_command(["sleep", "infinity"])
    assert ok is False

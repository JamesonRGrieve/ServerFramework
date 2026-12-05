# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests build apps only through the harness, which disposes them.

An app built with ``zephyrex.app.instance()`` and dropped keeps its SQLite
files, pooled connections and cleanup thread for the rest of the worker. The
extension boot tests built about 190 that way a run, and a worker ran out of
file descriptors (EMFILE), failing every test after them. Tests build apps
through ``zephyrex.testing.apps`` (``built_app``, ``build_for``,
``boot_alone``) or the fixtures, all of which dispose; this holds every test
module to that, so the leak cannot come back one file at a time.
"""

import ast
from pathlib import Path
from typing import List

_SRC = Path(__file__).resolve().parents[2]

# The builders that leave disposal to their caller, by module. A builder
# named in a string (a subprocess script) is not a call in this process, so
# it is not read.
BUILDERS = {
    "zephyrex.app": {"instance", "build_app", "create_app"},
    "zephyrex.extensions.conftest": {"build_extension_app"},
}

# Modules allowed to build an app directly, each with its reason.
ALLOWED = {
    "zephyrex/extensions/conftest.py": (
        "defines build_extension_app; every fixture builds it through "
        "extension_app_lifetime, which disposes"
    ),
    "zephyrex/testing/apps.py": "defines the disposing builders",
    "zephyrex/testing/fixtures.py": (
        "its server, mock_server, isolated_server and isolated_extension_server "
        "fixtures dispose every app they build"
    ),
    "zephyrex/lib/Dependencies_server_test.py": (
        "wraps instance() to give _ExtServerContext its own database; the "
        "test checks the context disposes the app"
    ),
    "zephyrex/testing/factories.py": (
        "create_test_extension_server is consumer API returning a TestClient; "
        "the caller disposes its .app (no caller in this repo)"
    ),
}


def harness_modules() -> List[Path]:
    """Every module a test can build an app through: test modules,
    conftests, the Abstract*Test bases and zephyrex.testing."""
    found = set(_SRC.rglob("*_test.py")) | set(_SRC.rglob("conftest*.py"))
    found |= set(_SRC.rglob("Abstract*Test.py")) | set(
        (_SRC / "zephyrex" / "testing").glob("*.py")
    )
    return sorted(found)


def direct_builds(source: str, name: str) -> List[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module in BUILDERS:
            found += [
                f"{name}:{node.lineno}: from {node.module} import {alias.name}"
                for alias in node.names
                if alias.name in BUILDERS[node.module]
            ]
        elif isinstance(node, ast.Attribute):
            module = ast.unparse(node.value)
            if node.attr in BUILDERS.get(module, ()):
                found.append(f"{name}:{node.lineno}: {module}.{node.attr}")
    return sorted(found, key=lambda hit: int(hit.split(":")[1]))


def test_direct_builds_names_each_way_in() -> None:
    source = (
        "import zephyrex.app\n"
        "def test_a():\n"
        "    from zephyrex.app import instance\n"
        "    zephyrex.app.build_app(None)\n"
        "SCRIPT = 'from zephyrex.app import instance'\n"
        "from zephyrex.app import settings\n"
        "from zephyrex.extensions.conftest import build_extension_app\n"
        "from zephyrex.extensions.conftest import extension_app_lifetime\n"
    )
    assert direct_builds(source, "m_test.py") == [
        "m_test.py:3: from zephyrex.app import instance",
        "m_test.py:4: zephyrex.app.build_app",
        "m_test.py:7: from zephyrex.extensions.conftest import build_extension_app",
    ]


def test_no_test_module_builds_an_app_directly() -> None:
    modules = harness_modules()
    assert len(modules) > 100
    assert _SRC / "zephyrex" / "extensions" / "AbstractEXTTest.py" in modules
    found = [
        hit
        for path in modules
        if str(path.relative_to(_SRC)) not in ALLOWED
        for hit in direct_builds(
            path.read_text(encoding="utf-8"), str(path.relative_to(_SRC))
        )
    ]
    assert found == [], (
        "build apps through zephyrex.testing.apps (built_app, build_for, "
        "boot_alone), which dispose them:\n" + "\n".join(found)
    )

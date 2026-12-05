# SPDX-License-Identifier: AGPL-3.0-or-later
"""AbstractRegistry, an empty ABC in lib.Environment that ModelRegistry and
ExtensionRegistry derived from and nothing checked against, is gone
(2026-12-05): SF Schema and SF Providers dropped the base first."""

from __future__ import annotations

import re
from pathlib import Path

from zephyrex.lib import Environment

SRC = Path(__file__).resolve().parents[1]


def test_environment_defines_no_registry_base():
    assert not hasattr(Environment, "AbstractRegistry")


def test_nothing_refers_to_it():
    pattern = re.compile(r"\bAbstractRegistry\b")
    users = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if path.name != Path(__file__).name
        and pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert users == []


def test_the_registries_still_import():
    from zephyrex.extensions.AbstractExtensionProvider import ExtensionRegistry
    from zephyrex.pydantic2.registry import ModelRegistry

    assert ModelRegistry.__mro__[-1] is object
    assert ExtensionRegistry.__mro__[-1] is object

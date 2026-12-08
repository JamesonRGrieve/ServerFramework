# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extensions the operator removed stay removed: no folder, no package
extra, nothing importable, and no extension in the tree that declares their
abilities.

``fileio`` read, wrote and ran files on the server's own disk for whoever
called it; it was never wired to anything and is deleted (2026-12-07)."""

import importlib
import importlib.util
import tomllib
from pathlib import Path
from typing import Set

import pytest

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension

_EXTENSIONS = Path(__file__).resolve().parent
_PYPROJECT = _EXTENSIONS.parents[2] / "pyproject.toml"

REMOVED = {"fileio": {"fileio_read", "fileio_write", "fileio_list", "fileio_delete"}}


def declared_abilities() -> Set[str]:
    """Every ability an extension in the tree declares."""
    found: Set[str] = set()
    for folder in sorted(_EXTENSIONS.iterdir()):
        if not folder.is_dir() or folder.name.startswith("__"):
            continue
        for module_file in folder.glob("EXT_*.py"):
            module = importlib.import_module(
                f"zephyrex.extensions.{folder.name}.{module_file.stem}"
            )
            for value in vars(module).values():
                if (
                    isinstance(value, type)
                    and issubclass(value, AbstractStaticExtension)
                    and value.__module__ == module.__name__
                ):
                    found |= set(getattr(value, "_abilities", set()) or set())
    return found


@pytest.mark.parametrize("name", sorted(REMOVED))
class TestARemovedExtension:
    def test_has_no_folder_and_cannot_be_imported(self, name):
        assert not (_EXTENSIONS / name).exists()
        assert importlib.util.find_spec(f"zephyrex.extensions.{name}") is None

    def test_is_no_package_extra(self, name):
        with _PYPROJECT.open("rb") as handle:
            extras = tomllib.load(handle)["project"]["optional-dependencies"]
        extra = name.replace("_", "-")
        assert extra not in extras
        assert f"zephyrex[{extra}]" not in extras["all"]

    def test_its_abilities_are_declared_by_no_extension(self, name):
        assert not REMOVED[name] & declared_abilities()

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extensions the operator removed stay removed: no folder, no package
extra, nothing importable, and no extension in the tree that declares their
abilities.

``fileio`` read, wrote and ran files on the server's own disk for whoever
called it; it was never wired to anything and is deleted (2026-12-07)."""

import importlib
import importlib.util
import sys
import tomllib
from pathlib import Path
from typing import List, Set

import pytest

from zephyrex.extensions.AbstractExtensionProvider import AbstractStaticExtension

_EXTENSIONS = Path(__file__).resolve().parent
_PYPROJECT = _EXTENSIONS.parents[2] / "pyproject.toml"

REMOVED = {"fileio": {"fileio_read", "fileio_write", "fileio_list", "fileio_delete"}}


def extension_modules() -> List[str]:
    """Every extension module in the tree: ``EXT_*.py``, not its tests. A test
    module is not an extension, and importing one runs its module-level code
    (a GGUF test's probe of Hugging Face reached the network from here,
    2026-12-08)."""
    return [
        f"zephyrex.extensions.{folder.name}.{module_file.stem}"
        for folder in sorted(_EXTENSIONS.iterdir())
        if folder.is_dir() and not folder.name.startswith("__")
        for module_file in sorted(folder.glob("EXT_*.py"))
        if not module_file.stem.endswith("_test")
    ]


def declared_abilities() -> Set[str]:
    """Every ability an extension in the tree declares."""
    found: Set[str] = set()
    for name in extension_modules():
        module = importlib.import_module(name)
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


def test_reading_the_declarations_imports_no_test_module():
    """The extensions are read, never their tests (see ``extension_modules``)."""
    assert extension_modules(), "found no extension module"
    assert not [name for name in extension_modules() if name.endswith("_test")]
    before = set(sys.modules)
    declared_abilities()
    imported = [name for name in set(sys.modules) - before if name.endswith("_test")]
    assert not imported, imported

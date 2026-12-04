# SPDX-License-Identifier: AGPL-3.0-or-later
"""The scoped importer's cache: a repeated import is answered from it, and a
change to the enabled extensions is not, against a real extensions tree on
disk."""

import sys
import uuid
from pathlib import Path
from typing import Callable, Iterator, List

import pytest

import zephyrex.extensions
from zephyrex.lib import Environment
from zephyrex.lib.Paths import set_extensions_root
from zephyrex.pydantic2.scoped_importer import ScopedModuleImporter

# A prefix no framework module uses, so only the tree below is discovered.
FILE_TYPE = "ZZCACHE"
MODULE_STEM = f"{FILE_TYPE}_probe"


@pytest.fixture
def extension_tree(tmp_path: Path) -> Iterator[Callable[[], str]]:
    """Point the extensions root at ``tmp_path``; the yielded factory adds
    a uniquely named extension holding one discoverable module. The
    extensions' modules and packages are unregistered afterwards."""
    created: List[str] = []

    def add_extension() -> str:
        name = f"zz_cache_{uuid.uuid4().hex[:8]}"
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{MODULE_STEM}.py").write_text("VALUE = 1\n")
        created.append(name)
        return name

    set_extensions_root(tmp_path)
    try:
        yield add_extension
    finally:
        set_extensions_root(None)
        for name in created:
            for module_name in [m for m in sys.modules if name in m]:
                del sys.modules[module_name]
            if hasattr(zephyrex.extensions, name):
                delattr(zephyrex.extensions, name)


def _enable(monkeypatch: pytest.MonkeyPatch, extensions: str) -> None:
    """Set ``APP_EXTENSIONS`` as ``env()`` reads it. Patch the settings object
    through its module at call time: building an app replaces
    ``Environment.settings``, so a reference imported earlier goes stale."""
    monkeypatch.setenv("APP_EXTENSIONS", extensions)
    monkeypatch.setattr(Environment.settings, "APP_EXTENSIONS", extensions)


def _module(extension: str) -> str:
    return f"zephyrex.extensions.{extension}.{MODULE_STEM}"


def test_a_repeated_import_is_served_from_the_cache(
    extension_tree: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard checked an attribute the importer never had, so every call
    rescanned and re-imported."""
    extension = extension_tree()
    _enable(monkeypatch, extension)
    importer = ScopedModuleImporter({})

    first = importer._scoped_import(file_type=FILE_TYPE, scopes=["extensions"])
    second = importer._scoped_import(file_type=FILE_TYPE, scopes=["extensions"])

    assert first == ([_module(extension)], [])
    assert second is first


def test_a_changed_extension_set_is_not_answered_from_the_cache(
    extension_tree: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before, after = extension_tree(), extension_tree()
    importer = ScopedModuleImporter({})

    _enable(monkeypatch, before)
    first = importer._scoped_import(file_type=FILE_TYPE, scopes=["extensions"])
    _enable(monkeypatch, after)
    second = importer._scoped_import(file_type=FILE_TYPE, scopes=["extensions"])

    assert first == ([_module(before)], [])
    assert second == ([_module(after)], [])


def test_clean_bypasses_the_cache(
    extension_tree: Callable[[], str], monkeypatch: pytest.MonkeyPatch
) -> None:
    extension = extension_tree()
    _enable(monkeypatch, extension)
    importer = ScopedModuleImporter({})

    first = importer._scoped_import(file_type=FILE_TYPE, scopes=["extensions"])
    fresh = importer._scoped_import(
        file_type=FILE_TYPE, scopes=["extensions"], clean=True
    )

    assert fresh == first
    assert fresh is not first


def test_an_enabled_extension_no_root_holds_stops_the_boot_naming_it(
    extension_tree: Callable[[], str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """It used to die on an undefined name inside the warning meant to say
    which extension was missing (NameError: ext_path)."""
    from zephyrex import StartupError

    present = extension_tree()
    _enable(monkeypatch, f"{present},zz_not_there")
    with pytest.raises(StartupError) as err:
        ScopedModuleImporter({})._scoped_import(
            file_type=FILE_TYPE, scopes=["extensions"]
        )
    message = str(err.value)
    assert "'zz_not_there'" in message
    assert str(tmp_path) in message
    assert "EXTENSIONS_PATH" in message


def test_modules_import_scope_by_scope_in_glob_order(
    extension_tree: Callable[[], str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The order is the enabled extensions' order, and within one extension
    the flat files in ``glob`` order, then its package-form modules. A
    dependency graph built from each file's imports once sat on top of this
    and never had an edge (it keyed classes without the ``zephyrex.`` root
    every import uses), so this order is the one boots have always had.
    Changing it is a decision, not a side effect."""
    import glob

    first, second = extension_tree(), extension_tree()
    for extension in (first, second):
        for stem in ("zulu", "alpha", "mike"):
            (tmp_path / extension / f"{FILE_TYPE}_{stem}.py").write_text("VALUE = 1\n")
        package = tmp_path / extension / f"{FILE_TYPE}_pkg"
        package.mkdir()
        (package / "__init__.py").write_text("VALUE = 1\n")
    _enable(monkeypatch, f"{second},{first}")

    imported, errors = ScopedModuleImporter({})._scoped_import(
        file_type=FILE_TYPE, scopes=["extensions"]
    )

    expected = []
    for extension in (second, first):
        root = tmp_path / extension
        files = glob.glob(str(root / f"{FILE_TYPE}_*.py"))
        packages = [
            p for p in glob.glob(str(root / f"{FILE_TYPE}_*")) if Path(p).is_dir()
        ]
        expected += [f"zephyrex.extensions.{extension}.{Path(f).stem}" for f in files]
        expected += [
            f"zephyrex.extensions.{extension}.{Path(p).name}" for p in packages
        ]
    assert errors == []
    assert imported == expected
    assert len(imported) == 10

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A permission reference that leads nowhere stops the boot.

A model's ``permission_references`` names the records it takes its access
from, each through a ``<name>_id`` column (StaticPermissions.referenced_class).
One naming no column or no table used to boot silently, and every check
through it was refused (billing's CostSummary named ``meta_logging``, which
it has no column for). The registry now refuses to build, naming the model,
the reference and the missing column; and every bundled model's references
resolve."""

from pathlib import Path
from typing import Any, Dict, List

import pytest

from zephyrex.database.StaticPermissions import referenced_class
from zephyrex.extensions.media.BLL_Media import WatchListMemberModel
from zephyrex.testing.apps import boot_alone

EXTENSIONS_DIR = Path(__file__).resolve().parent.parent / "extensions"
BUNDLED_EXTENSIONS = sorted(
    {
        path.parent.name
        for path in EXTENSIONS_DIR.glob("*/EXT_*.py")
        if not path.name.endswith("_test.py")
    }
)


def _unresolved(db_manager: Any) -> Dict[str, List[str]]:
    found: Dict[str, List[str]] = {}
    for mapper in db_manager.Base.registry.mappers:
        cls = mapper.class_
        for ref_name in getattr(cls, "permission_references", None) or ():
            if referenced_class(cls, ref_name) is None:
                found.setdefault(cls.__name__, []).append(ref_name)
    return found


def test_a_dangling_reference_stops_the_boot(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        WatchListMemberModel, "permission_references", ["nowhere"], raising=True
    )
    with pytest.raises(Exception) as refused:
        with boot_alone("media", tmp_path, "permrefs"):
            pass
    message = str(refused.value)
    assert "WatchListMember" in message, message
    assert "nowhere" in message, message
    assert "nowhere_id" in message, message


def test_the_walk_reaches_declared_references(tmp_path: Path):
    """Positive control: media's models declare references that resolve,
    so the walk below sees references, not an empty registry."""
    assert "billing" in BUNDLED_EXTENSIONS and "media" in BUNDLED_EXTENSIONS
    with boot_alone("media", tmp_path, "permrefs") as db_manager:
        declared = [
            mapper.class_.__name__
            for mapper in db_manager.Base.registry.mappers
            if getattr(mapper.class_, "permission_references", None)
        ]
        assert declared, "no model declares a permission reference"
        assert _unresolved(db_manager) == {}


@pytest.mark.parametrize("extension", BUNDLED_EXTENSIONS)
def test_every_bundled_reference_resolves(extension: str, tmp_path: Path):
    with boot_alone(extension, tmp_path, "permrefs") as db_manager:
        assert _unresolved(db_manager) == {}

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every migration chain has exactly one head.

Core's chain (``database/migrations/versions``) and each extension's
(``extensions/<name>/migrations/versions``) upgrade to ``head``. Two
revisions that both follow the same parent (a branch's new migration and
one main added beside it, merged without a conflict) leave two heads, and
then every app boot fails with alembic's "Multiple head revisions". That
broke a whole gate once. This guard names the chain and both revisions
without booting anything."""

import importlib.util
from pathlib import Path
from typing import Dict, List, Set, Tuple

import pytest

PACKAGE = Path(__file__).resolve().parents[2]


def _chains() -> List[Path]:
    core = PACKAGE / "database" / "migrations" / "versions"
    extensions = sorted((PACKAGE / "extensions").glob("*/migrations/versions"))
    return [core, *extensions]


def _revisions(versions: Path) -> Tuple[Dict[str, str], Set[str]]:
    """``{revision: file}`` and every revision something follows."""
    revisions: Dict[str, str] = {}
    followed: Set[str] = set()
    for path in sorted(versions.glob("*.py")):
        if path.name.startswith("__") or path.name.endswith("_test.py"):
            continue
        spec = importlib.util.spec_from_file_location(f"_heads_{path.stem}", path)
        assert spec is not None and spec.loader is not None, path
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        revision = getattr(module, "revision", None)
        if revision is None:
            continue
        revisions[str(revision)] = path.name
        down = getattr(module, "down_revision", None)
        if isinstance(down, (list, tuple)):
            followed.update(str(d) for d in down)
        elif down is not None:
            followed.add(str(down))
    return revisions, followed


def test_the_chains_are_found() -> None:
    chains = _chains()
    names = {chain.parents[1].name for chain in chains}
    # The walk reaches core and the extensions it should.
    assert "database" in names
    assert {"auth_invitations", "saml_consumer"} <= names


@pytest.mark.parametrize("versions", _chains(), ids=lambda path: path.parents[1].name)
def test_a_chain_has_exactly_one_head(versions: Path) -> None:
    revisions, followed = _revisions(versions)
    if not revisions:
        pytest.skip("no migrations")
    heads = sorted(r for r in revisions if r not in followed)
    assert (
        len(heads) == 1
    ), f"{versions.parents[1].name} has {len(heads)} heads: " + ", ".join(
        f"{head} ({revisions[head]})" for head in heads
    )

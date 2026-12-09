# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model whose ``team_id`` names an audience keeps a create rule of its
own.

``team_id_names_audience = True`` lifts finding 12's rule (a record naming a
team is created by a live member of it) for a model whose ``team_id`` is
who the row is for, such as a grant's grantee. The flag must never become a
silent way round that rule: every model that sets it has a manager with its
own ``create_validation``."""

import importlib
from pathlib import Path
from typing import List

import zephyrex
from zephyrex.database.StaticPermissions import team_id_names_audience

_ROOT = Path(next(iter(zephyrex.__path__)))


def _business_modules() -> List[str]:
    """Every ``BLL_*`` module under the package, found by walking the files:
    the packages have no ``__init__.py``, so ``pkgutil`` does not reach
    them."""
    names = []
    for path in sorted(_ROOT.rglob("BLL_*.py")):
        if path.stem.endswith("_test"):
            continue
        relative = path.relative_to(_ROOT).with_suffix("")
        names.append(".".join(("zephyrex", *relative.parts)))
    return names


def _flagged_models() -> List[type]:
    found = []
    for name in _business_modules():
        try:
            module = importlib.import_module(name)
        except Exception:  # noqa: BLE001 - an optional dependency is missing
            continue
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and value.__module__ == module.__name__
                and team_id_names_audience(value)
            ):
                found.append(value)
    return found


def test_the_walk_reaches_the_business_modules() -> None:
    names = _business_modules()
    assert "zephyrex.extensions.acl_rbac.BLL_ACL" in names
    assert len(names) > 20


def test_the_flagged_models_are_found() -> None:
    names = {model.__name__ for model in _flagged_models()}
    assert names, "no model is flagged: the walk found nothing"
    assert "PermissionModel" in names


def test_every_flagged_model_checks_its_own_creates() -> None:
    for model in _flagged_models():
        manager = getattr(model, "Manager", None)
        assert manager is not None, f"{model.__name__} has no manager"
        # The framework's base managers define a do-nothing default; only
        # one defined below them is the model's own rule.
        own = [
            klass
            for klass in manager.__mro__
            if "create_validation" in vars(klass)
            and not klass.__module__.startswith("zephyrex.logic.AbstractLogicManager")
        ]
        assert own, (
            f"{model.__name__} sets team_id_names_audience but its manager "
            f"{manager.__name__} has no create_validation of its own"
        )

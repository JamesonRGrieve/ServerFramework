# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model whose ``team_id`` names an audience keeps a create rule of its
own.

``team_id_names_audience = True`` lifts finding 12's rule (a record naming a
team is created by a live member of it) for a model whose ``team_id`` is
who the row is for, such as a grant's grantee. The flag must never become a
silent way round that rule: every model that sets it has a manager with its
own ``create_validation``."""

import importlib
import pkgutil
from typing import List

import zephyrex
from zephyrex.database.StaticPermissions import team_id_names_audience


def _flagged_models() -> List[type]:
    found = []
    for info in pkgutil.walk_packages(zephyrex.__path__, "zephyrex."):
        leaf = info.name.rsplit(".", 1)[-1]
        if not leaf.startswith("BLL_") or leaf.endswith("_test"):
            continue
        try:
            module = importlib.import_module(info.name)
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


def test_the_flagged_models_are_found() -> None:
    names = {model.__name__ for model in _flagged_models()}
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

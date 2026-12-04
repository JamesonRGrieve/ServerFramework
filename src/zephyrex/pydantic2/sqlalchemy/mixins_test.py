# SPDX-License-Identifier: AGPL-3.0-or-later
"""``DatabaseMixin.DB``: the table class is built once per declarative base,
and every later call returns it without further work."""

from unittest.mock import patch

from sqlalchemy.orm import declarative_base

from zephyrex.logic.AbstractLogicManager import ApplicationModel, ModelMeta
from zephyrex.pydantic2.sqlalchemy import mixins


class LampDbProbeModel(ApplicationModel, metaclass=ModelMeta):
    name: str


def test_a_cached_table_class_is_returned_without_logging() -> None:
    # Managers and the RBAC filter builder call ``DB`` several times per
    # query; each call formatted and logged a debug line first.
    base = declarative_base()
    built = LampDbProbeModel.DB(base)
    with patch.object(mixins.logger, "debug") as debug:
        assert LampDbProbeModel.DB(base) is built
        assert LampDbProbeModel.DB(base) is built
    debug.assert_not_called()


def test_each_declarative_base_gets_its_own_table_class() -> None:
    first, second = declarative_base(), declarative_base()
    assert LampDbProbeModel.DB(first) is not LampDbProbeModel.DB(second)

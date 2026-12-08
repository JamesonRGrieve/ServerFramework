# SPDX-License-Identifier: AGPL-3.0-or-later
"""The extension offers what it implements and nothing else: every ability
it declares has an ``@ability`` method behind it, and the S3 target the
operator removed (#25) is gone rather than a stub that raises."""

from __future__ import annotations

import inspect
from typing import Set

from zephyrex.extensions.backup_restore import BLL_Backup
from zephyrex.extensions.backup_restore.EXT_BackupRestore import EXT_BackupRestore


def _implemented(cls: type) -> Set[str]:
    """The names of the ``@ability`` methods on ``cls``."""
    return {
        info["name"]
        for _, member in inspect.getmembers(cls)
        if (info := getattr(member, "_ability_info", None)) is not None
    }


def test_every_declared_ability_is_implemented() -> None:
    assert EXT_BackupRestore._abilities <= _implemented(EXT_BackupRestore)


def test_the_s3_target_is_gone() -> None:
    assert not hasattr(BLL_Backup, "S3BackupTarget")
    assert "S3BackupTarget" not in BLL_Backup.__all__

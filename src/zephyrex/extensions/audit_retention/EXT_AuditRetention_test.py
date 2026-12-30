# SPDX-License-Identifier: AGPL-3.0-or-later
"""The extension offers what it implements and nothing else: every ability
it declares has an ``@ability`` method behind it. It once declared
retention_policy, retention_archive and legal_hold with none behind them
(#25); all three are built since."""

from __future__ import annotations

import inspect
from typing import Set

from zephyrex.extensions.audit_retention.EXT_AuditRetention import EXT_AuditRetention


def _implemented(cls: type) -> Set[str]:
    """The names of the ``@ability`` methods on ``cls``."""
    return {
        info["name"]
        for _, member in inspect.getmembers(cls)
        if (info := getattr(member, "_ability_info", None)) is not None
    }


def test_every_declared_ability_is_implemented() -> None:
    assert EXT_AuditRetention._abilities == {
        "retention_policy",
        "legal_hold",
        "retention_archive",
    }
    assert EXT_AuditRetention._abilities == _implemented(EXT_AuditRetention)

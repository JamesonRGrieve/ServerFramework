# SPDX-License-Identifier: AGPL-3.0-or-later
"""The extension offers what it implements and nothing else: every ability
it declares has an ``@ability`` method behind it, and it names no archive
store it does not ship. It declared retention_policy, retention_archive
and legal_hold with none behind them, and claimed archival to S3/GCS
(both removed as backup_restore's were, #25)."""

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
    assert EXT_AuditRetention._abilities <= _implemented(EXT_AuditRetention)


def test_it_claims_no_store_it_does_not_ship() -> None:
    """Archival goes to the object storage a deployment supplies; no S3 or
    GCS adapter ships, so neither the class nor the manifest names one."""
    import tomllib
    from pathlib import Path

    manifest = tomllib.loads(
        (Path(__file__).parent / "manifest.toml").read_text(encoding="utf-8")
    )
    for description in (EXT_AuditRetention.description, manifest["description"]):
        assert "S3" not in description and "GCS" not in description, description

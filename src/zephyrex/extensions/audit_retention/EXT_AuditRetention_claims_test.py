# SPDX-License-Identifier: AGPL-3.0-or-later
"""The extension names no archive store it does not ship. It claimed
archival to S3/GCS; what ships is one callback that uploads to the
object storage a deployment supplies (removed as backup_restore's S3
claim was, #25)."""

from __future__ import annotations

import tomllib
from pathlib import Path

from zephyrex.extensions.audit_retention.EXT_AuditRetention import EXT_AuditRetention


def test_it_claims_no_store_it_does_not_ship() -> None:
    manifest = tomllib.loads(
        (Path(__file__).parent / "manifest.toml").read_text(encoding="utf-8")
    )
    for description in (EXT_AuditRetention.description, manifest["description"]):
        assert "S3" not in description and "GCS" not in description, description

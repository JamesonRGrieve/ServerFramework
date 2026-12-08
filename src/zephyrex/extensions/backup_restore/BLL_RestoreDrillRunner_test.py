# SPDX-License-Identifier: AGPL-3.0-or-later
"""Integration test for the Item 79 restore-drill runner.

Drives the full runner end-to-end: seed a SQLite DB, take a snapshot,
restore into a scratch DB, smoke-test, write the JSON report. Skipped
when ``sqlite3`` is not on PATH (CI hosts and most dev hosts have it).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zephyrex.testing.tools import tool_path


@pytest.fixture
def _have_sqlite3():
    tool_path("sqlite3", "the drill dumps and restores through the sqlite3 shell")


def test_runner_reports_success(tmp_path, monkeypatch, _have_sqlite3):
    """End-to-end runner success path: seed → snapshot → restore → smoke
    → report. The runner writes the report to ``/tmp/restore_drill_report.json``
    by module-level constant; we patch it to a tmp path here."""
    from zephyrex.extensions.backup_restore import BLL_RestoreDrillRunner as runner

    report_path = tmp_path / "report.json"
    monkeypatch.setattr(runner, "REPORT_PATH", str(report_path))

    rc = runner.main()
    assert rc == 0
    payload = json.loads(report_path.read_text())
    assert payload["success"] is True
    assert payload["smoke_test_pass"] is True
    assert payload["duration_seconds"] >= 0

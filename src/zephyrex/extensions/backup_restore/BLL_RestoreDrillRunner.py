# SPDX-License-Identifier: AGPL-3.0-or-later
"""CLI runner for the Item 79 monthly restore drill.

Invoked from `.github/workflows/restore-drill.yml`. Builds a tiny SQLite
database, takes a snapshot via `SqliteBackupCommand`, then drives
`RestoreDrillService` against the snapshot to verify the restore path
end-to-end. Writes a JSON report to `/tmp/restore_drill_report.json`
and exits non-zero on drill failure.

Designed to be self-contained — no framework BLL/extension surface, just
the `lib/Backup.py` primitives — so the workflow does not need a live
Postgres or any of the framework's optional dependencies.
"""

from __future__ import annotations

import json
import os
import sys
import sqlite3
import tempfile
from pathlib import Path

from zephyrex.extensions.backup_restore.BLL_Backup import (
    DrillReport,
    LocalFilesystemBackupTarget,
    RestoreDrillService,
    SqliteBackupCommand,
)

REPORT_PATH = "/tmp/restore_drill_report.json"


def _seed_source_db(path: str) -> None:
    """Create a small source DB so the dump has something to back up."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            "CREATE TABLE drill_probe (id INTEGER PRIMARY KEY, msg TEXT);"
            "INSERT INTO drill_probe (msg) VALUES ('item-79-drill');"
        )
        conn.commit()
    finally:
        conn.close()


def _run() -> DrillReport:
    workdir = Path(tempfile.mkdtemp(prefix="restore-drill-"))
    source = str(workdir / "source.db")
    scratch = str(workdir / "scratch.db")
    target_root = str(workdir / "target")

    _seed_source_db(source)

    target = LocalFilesystemBackupTarget(target_root)
    command = SqliteBackupCommand(db_path=source)

    # Take a snapshot first so the drill has something to restore — streamed
    # (not buffered) so a large DB never has to be held whole in memory.
    with command.dump_stream() as stream:
        target.upload(stream, "snapshots/drill-snapshot.bin")

    drill = RestoreDrillService(
        requester_id="ci-restore-drill",
        command=command,
        scratch_db=scratch,
        target=target,
        # ScheduledService base requires interval; the drill is fired manually.
        interval_seconds=10,
    )
    return drill.run_drill()


def _write_report(payload: dict) -> None:
    """Write the report to ``REPORT_PATH`` without following what is there.

    The path is fixed and in a world-writable directory (the workflow
    uploads it), so another local user could plant a symlink there that an
    ``open`` would follow and overwrite its target. The report goes to a
    fresh owner-only file beside it and is renamed over the path: a rename
    replaces a symlink, it never writes through one."""
    target = Path(REPORT_PATH)
    fd, staged = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(staged, target)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise


def main() -> int:
    try:
        report = _run()
    except Exception as exc:  # noqa: BLE001
        _write_report({"success": False, "error": f"{type(exc).__name__}: {exc}"})
        print(f"Drill runner crashed: {exc}", file=sys.stderr)
        return 2

    _write_report(report.to_dict())
    if not report.success:
        print(f"Drill failed: {report.error or 'smoke test failed'}", file=sys.stderr)
        return 1
    print(f"Drill succeeded in {report.duration_seconds:.3f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())

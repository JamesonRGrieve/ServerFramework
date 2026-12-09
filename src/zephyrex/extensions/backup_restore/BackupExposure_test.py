# SPDX-License-Identifier: AGPL-3.0-or-later
"""A backup exposes nothing to other local users: the database password
never reaches a process's argv, a dump is owner-only, and the drill report
is never written through a planted symlink."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.backup_restore.BLL_Backup import (
    LocalFilesystemBackupTarget,
    PgDumpBackupCommand,
    libpq_connection,
)

URL = "postgresql://backup:s3cr%40t@db.internal:5433/app"


class _Recorded:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def run(self, argv: List[str], **kwargs: Any) -> Any:
        self.calls.append({"argv": argv, "env": kwargs.get("env")})
        return subprocess.CompletedProcess(argv, 0, stdout=b"-- dump", stderr=b"")


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> _Recorded:
    calls = _Recorded()
    monkeypatch.setattr(subprocess, "run", calls.run)
    return calls


class TestThePassword:
    def test_it_is_taken_out_of_the_url_and_into_the_environment(self) -> None:
        url, environment = libpq_connection(URL)
        assert url == "postgresql://backup@db.internal:5433/app"
        assert environment["PGPASSWORD"] == "s3cr@t"

    def test_a_url_without_one_is_unchanged(self) -> None:
        url, environment = libpq_connection("postgresql://db.internal/app")
        assert url == "postgresql://db.internal/app"
        assert environment == dict(os.environ)

    def test_an_ipv6_host_keeps_its_brackets(self) -> None:
        url, _ = libpq_connection("postgresql://u:p@[::1]:5432/app")
        assert url == "postgresql://u@[::1]:5432/app"

    def test_the_sqlalchemy_driver_suffix_is_taken_off_the_scheme(self) -> None:
        """The server's own URL reads postgresql+psycopg://, which libpq
        (pg_dump, psql) refuses."""
        url, environment = libpq_connection(
            "postgresql+psycopg://backup:s3cr%40t@db.internal:5433/app"
        )
        assert url == "postgresql://backup@db.internal:5433/app"
        assert environment["PGPASSWORD"] == "s3cr@t"
        url, _ = libpq_connection("postgresql+psycopg://db.internal/app")
        assert url == "postgresql://db.internal/app"

    def test_no_command_gets_it_in_argv(self, recorded: _Recorded) -> None:
        command = PgDumpBackupCommand(URL)
        command.dump()
        command.restore(b"", URL)
        command.smoke_test(URL)
        assert len(recorded.calls) == 3
        for call in recorded.calls:
            assert not [arg for arg in call["argv"] if "s3cr" in arg]
            assert call["env"]["PGPASSWORD"] == "s3cr@t"

    def test_the_streamed_dump_does_not_either(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen: Dict[str, Any] = {}

        class _Proc:
            stdout = io.BytesIO(b"-- dump")
            stderr = io.BytesIO(b"")

            def wait(self) -> int:
                return 0

        def popen(argv: List[str], **kwargs: Any) -> _Proc:
            seen.update(argv=argv, env=kwargs.get("env"))
            return _Proc()

        monkeypatch.setattr(subprocess, "Popen", popen)
        with PgDumpBackupCommand(URL).dump_stream() as stream:
            assert stream.read() == b"-- dump"
        assert not [arg for arg in seen["argv"] if "s3cr" in arg]
        assert seen["env"]["PGPASSWORD"] == "s3cr@t"


class TestADump:
    def test_it_is_owner_only_whatever_the_umask(self, tmp_path: Path) -> None:
        previous = os.umask(0o022)
        try:
            target = LocalFilesystemBackupTarget(str(tmp_path / "backups"))
            written = Path(target.upload(io.BytesIO(b"rows"), "nightly/a.bin"))
        finally:
            os.umask(previous)
        assert stat.S_IMODE(written.stat().st_mode) == 0o600
        assert stat.S_IMODE(written.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE((tmp_path / "backups").stat().st_mode) == 0o700

    def test_an_existing_wider_file_is_narrowed(self, tmp_path: Path) -> None:
        target = LocalFilesystemBackupTarget(str(tmp_path))
        existing = tmp_path / "a.bin"
        existing.write_bytes(b"old")
        existing.chmod(0o644)
        target.upload(io.BytesIO(b"new"), "a.bin")
        assert stat.S_IMODE(existing.stat().st_mode) == 0o600
        assert existing.read_bytes() == b"new"


class TestTheDrillReport:
    def test_it_replaces_a_planted_symlink_and_leaves_its_target_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from zephyrex.extensions.backup_restore import BLL_RestoreDrillRunner as runner

        victim = tmp_path / "victim"
        victim.write_text("untouched")
        report = tmp_path / "report.json"
        report.symlink_to(victim)
        monkeypatch.setattr(runner, "REPORT_PATH", str(report))

        runner._write_report({"success": True})

        assert victim.read_text() == "untouched"
        assert not report.is_symlink()
        assert json.loads(report.read_text()) == {"success": True}
        assert not [p for p in tmp_path.iterdir() if p.name.startswith(".report")]

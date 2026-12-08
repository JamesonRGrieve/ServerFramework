# SPDX-License-Identifier: AGPL-3.0-or-later
"""#230: dump_stream() streams the snapshot without buffering it in memory."""

import sqlite3
import subprocess

import pytest

from zephyrex.extensions.backup_restore.BLL_Backup import SqliteBackupCommand
from zephyrex.testing.tools import requires_tool

# SqliteBackupCommand dumps and restores through the sqlite3 shell.
needs_sqlite3 = requires_tool("sqlite3", "SqliteBackupCommand runs the sqlite3 shell")


def _make_db(path) -> None:
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE widgets (id INTEGER PRIMARY KEY, name TEXT)")
    con.execute("INSERT INTO widgets (name) VALUES ('alpha')")
    con.commit()
    con.close()


@needs_sqlite3
class TestSqliteDumpStream:
    def test_streams_full_dump(self, tmp_path):
        db = tmp_path / "src.db"
        _make_db(db)
        cmd = SqliteBackupCommand(db_path=str(db))
        with cmd.dump_stream() as stream:
            data = stream.read()
        assert b"CREATE TABLE widgets" in data
        assert b"alpha" in data
        # Streamed output equals the buffered dump() byte-for-byte.
        assert data == cmd.dump()

    def test_nonzero_exit_raises(self, tmp_path):
        # A directory is not a valid SQLite DB, so sqlite3 exits non-zero -- the
        # context manager must surface that on exit rather than silently
        # succeeding with a truncated/empty artifact.
        cmd = SqliteBackupCommand(db_path=str(tmp_path))
        with pytest.raises(subprocess.CalledProcessError):
            with cmd.dump_stream() as stream:
                stream.read()


class _NoWholeReads:
    """A downloaded artifact that refuses to be read whole: a restore must
    take it a chunk at a time."""

    def __init__(self, data: bytes) -> None:
        import io

        self._inner = io.BytesIO(data)

    def read(self, size: int = -1) -> bytes:
        assert size is not None and size >= 0, "the artifact was read whole"
        return self._inner.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestRestoreStream:
    @needs_sqlite3
    def test_sqlite_restores_a_stream_a_chunk_at_a_time(self, tmp_path):
        source = tmp_path / "src.db"
        _make_db(source)
        dumped = SqliteBackupCommand(db_path=str(source)).dump()
        scratch = tmp_path / "scratch.db"
        SqliteBackupCommand(db_path=str(source)).restore_stream(
            _NoWholeReads(dumped), str(scratch)
        )
        con = sqlite3.connect(str(scratch))
        assert con.execute("SELECT name FROM widgets").fetchall() == [("alpha",)]
        con.close()

    @needs_sqlite3
    def test_a_failed_restore_raises(self, tmp_path):
        cmd = SqliteBackupCommand(db_path=str(tmp_path / "x.db"))
        with pytest.raises(subprocess.CalledProcessError):
            cmd.restore_stream(
                _NoWholeReads(b"NOT SQL AT ALL;\n"), str(tmp_path / "s.db")
            )

    @needs_sqlite3
    def test_the_drill_streams_the_snapshot(self, tmp_path):
        from zephyrex.extensions.backup_restore.BLL_Backup import (
            LocalFilesystemBackupTarget,
            RestoreDrillService,
        )

        source = tmp_path / "src.db"
        _make_db(source)
        command = SqliteBackupCommand(db_path=str(source))
        target = LocalFilesystemBackupTarget(str(tmp_path / "target"))
        with command.dump_stream() as stream:
            target.upload(stream, "snapshots/s.bin")
        real_download = target.download
        target.download = lambda key: _NoWholeReads(real_download(key).read())
        report = RestoreDrillService(
            requester_id="test",
            command=command,
            scratch_db=str(tmp_path / "scratch.db"),
            target=target,
            interval_seconds=10,
        ).run_drill()
        assert report.error is None and report.success, report.error

    def test_pg_restore_stream_keeps_the_password_out_of_argv(self, monkeypatch):
        import io

        from zephyrex.extensions.backup_restore.BLL_Backup import PgDumpBackupCommand

        seen: dict = {}

        class _Proc:
            def __init__(self):
                self.stdin = io.BytesIO()
                self.stdin.close = lambda: None
                self.stderr = io.BytesIO(b"")

            def wait(self):
                return 0

        def popen(argv, **kwargs):
            seen.update(argv=argv, env=kwargs.get("env"))
            return _Proc()

        monkeypatch.setattr(subprocess, "Popen", popen)
        url = "postgresql://backup:s3cr%40t@db.internal:5433/app"
        PgDumpBackupCommand(url).restore_stream(io.BytesIO(b"-- sql"), url)
        assert not [arg for arg in seen["argv"] if "s3cr" in arg]
        assert seen["env"]["PGPASSWORD"] == "s3cr@t"

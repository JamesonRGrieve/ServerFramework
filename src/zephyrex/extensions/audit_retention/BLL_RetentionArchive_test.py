# SPDX-License-Identifier: AGPL-3.0-or-later
"""Archives of audit rows: encrypted, read back before anything is deleted,
and in a store no cloud ability reaches (Security Auditor, 2026-12-30). The
store is a real local-disk instance of the cloud extension."""

from __future__ import annotations

import asyncio
import base64
import os
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.audit_retention import BLL_RetentionArchive as archive_module
from zephyrex.extensions.audit_retention.BLL_RetentionArchive import (
    ArchiveRefused,
    CloudArchives,
    archive_keys,
    batches,
    seal,
    unseal,
)
from zephyrex.extensions.audit_retention.BLL_RetentionPolicy import RetentionPolicy
from zephyrex.extensions.audit_retention.BLL_RetentionService import (
    RetentionRegistration,
    RetentionService,
)
from zephyrex.extensions.audit_retention.EXT_AuditRetention import (
    ARCHIVE_INSTANCE_SETTING,
    ARCHIVE_KEYS_SETTING,
    EXT_AuditRetention,
)
from zephyrex.extensions.audit_retention.MemoryArchives import MemoryArchives
from zephyrex.extensions.audit_retention.MemoryHolds import MemoryHolds
from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud
from zephyrex.extensions.cloud.PRV_LocalDisk import PRV_LocalDisk_Cloud
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import create_user, provider_instance_as

SetEnv = Callable[[str, str], None]


def new_key(key_id: str) -> str:
    return f"{key_id}:{base64.b64encode(os.urandom(32)).decode()}"


class TestKeys:
    def test_the_first_encrypts_and_all_are_read(self, set_env: SetEnv) -> None:
        set_env(ARCHIVE_KEYS_SETTING, f"{new_key('2027')}, {new_key('2026')}")
        assert [key_id for key_id, _ in archive_keys()] == ["2027", "2026"]

    @pytest.mark.parametrize(
        "value",
        [
            "",
            base64.b64encode(b"k" * 32).decode(),
            "short:" + base64.b64encode(b"k" * 16).decode(),
            "words:not base64 at all",
            "a b:" + base64.b64encode(b"k" * 32).decode(),
            ",".join(["one:" + base64.b64encode(b"k" * 32).decode()] * 2),
        ],
        ids=["unset", "no id", "too short", "not base64", "bad id", "id twice"],
    )
    def test_what_is_no_key_is_refused_without_repeating_it(
        self, set_env: SetEnv, value: str
    ) -> None:
        set_env(ARCHIVE_KEYS_SETTING, value)
        with pytest.raises(ArchiveRefused) as refused:
            archive_keys()
        for part in value.replace(":", ",").split(","):
            assert len(part) < 8 or part not in str(refused.value)

    def test_a_file_opens_only_with_its_key_at_its_path_unchanged(self) -> None:
        key, other = os.urandom(32), os.urandom(32)
        stored = seal(b"rows", key, "a/b")
        assert unseal(stored, key, "a/b") == b"rows"
        changed = stored[:-1] + bytes([stored[-1] ^ 1])
        for attempt in (
            (stored, other, "a/b"),
            (stored, key, "a/c"),
            (changed, key, "a/b"),
            (b"", key, "a/b"),
        ):
            with pytest.raises(ArchiveRefused):
                unseal(*attempt)


class TestBatches:
    def test_they_keep_order_and_stay_under_the_limit(self) -> None:
        rows = [{"id": n, "note": "x" * 50} for n in range(10)]
        groups = list(batches(rows, max_bytes=200))
        assert [row for group in groups for row in group] == rows
        assert len(groups) > 1 and max(map(len, groups)) > 1

    def test_a_row_over_the_limit_goes_alone(self) -> None:
        rows: List[Dict[str, Any]] = [
            {"id": 1},
            {"id": 2, "note": "x" * 500},
            {"id": 3},
        ]
        assert [len(g) for g in batches(rows, max_bytes=100)] == [1, 1, 1]

    def test_a_failure_keeps_only_what_is_not_archived(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "zephyrex.extensions.audit_retention.BLL_RetentionService.batches",
            lambda rows: [[row] for row in rows],
        )
        live = Live(3)
        archives = MemoryArchives()

        def full_after_one() -> None:
            if archives.files:
                raise RuntimeError("full")

        archives._before = full_after_one
        report = live.run(archives)
        assert live.ids() == ["1", "2"]
        assert (report.archived_count, report.purged_count) == (1, 1)
        assert report.skipped_due_to_archive_failure == 2


class Live:
    """Expired rows of one class, and a pass over them."""

    def __init__(self, count: int = 2) -> None:
        self.name = f"class/{uuid.uuid4().hex[:8]}"
        self.rows: List[Dict[str, Any]] = [
            {"id": str(n), "user_id": "someone", "action": "secret-action"}
            for n in range(count)
        ]

    def ids(self) -> List[str]:
        return [row["id"] for row in self.rows]

    def _delete(self, rows: Any) -> int:
        gone = {row["id"] for row in rows}
        self.rows = [row for row in self.rows if row["id"] not in gone]
        return len(gone)

    def service(self, archives: Any) -> RetentionService:
        return RetentionService(
            [
                RetentionRegistration(
                    name=self.name,
                    policy=RetentionPolicy(window="30d", archive_to="cloud"),
                    expired_query=lambda _cutoff: list(self.rows),
                    delete=self._delete,
                )
            ],
            holds=MemoryHolds(),
            archives=archives,
        )

    def run(self, archives: Any) -> Any:
        [report] = self.service(archives).run_pass()
        return report


class ArchiveServer(ExtensionServerMixin):
    extension_class = EXT_AuditRetention
    with_optional_extensions = ("cloud", "ai_agents")

    @pytest.fixture
    def archives(self, server: Any) -> CloudArchives:
        registry = server.app.state.model_registry
        return CloudArchives(lambda: registry)

    @pytest.fixture
    def store(self, server: Any, tmp_path: Path, set_env: SetEnv) -> Any:
        """The archive's store, configured, with a key."""
        instance = self._instance(server, tmp_path, reserved_for="audit_retention")
        set_env(ARCHIVE_INSTANCE_SETTING, str(instance.id))
        set_env(ARCHIVE_KEYS_SETTING, new_key("first"))
        return instance

    @staticmethod
    def _instance(server: Any, folder: Path, **settings: str) -> Any:
        return provider_instance_as(
            server.app.state.model_registry,
            PRV_LocalDisk_Cloud.name,
            {"directory": str(folder), **settings},
        )

    @staticmethod
    def files(folder: Path) -> List[Path]:
        return [path for path in folder.rglob("*") if path.is_file()]


class TestArchiving(ArchiveServer):
    def test_rows_are_stored_encrypted_recorded_and_then_deleted(
        self, archives, store, tmp_path
    ):
        live = Live()
        report = live.run(archives)
        assert report.errors == []
        assert (report.archived_count, report.purged_count) == (2, 2)
        assert live.ids() == []
        [file] = self.files(tmp_path)
        assert b"secret-action" not in file.read_bytes()
        [record] = archives.listed(live.name, 10)
        assert (record.row_count, record.key_id) == (2, "first")
        assert record.path == file.relative_to(tmp_path).as_posix()
        assert report.archives == [{"id": record.id, "sha256": record.sha256}]
        assert archives.verify(record.id) is True

    async def test_a_pass_inside_a_running_loop_archives_too(self, archives, store):
        live = Live()
        assert live.run(archives).purged_count == 2
        again = Live()
        report = await asyncio.to_thread(again.run, archives)
        assert report.purged_count == 2

    def test_after_a_new_key_older_archives_are_still_read(
        self, archives, store, set_env
    ):
        live = Live()
        live.run(archives)
        [record] = archives.listed(live.name, 10)
        first = env(ARCHIVE_KEYS_SETTING)
        set_env(ARCHIVE_KEYS_SETTING, f"{new_key('second')},{first}")
        assert archives.verify(record.id) is True
        set_env(ARCHIVE_KEYS_SETTING, new_key("second"))
        with pytest.raises(ArchiveRefused, match="key first is not configured"):
            archives.verify(record.id)

    def test_a_changed_file_is_told(self, archives, store, tmp_path):
        live = Live()
        live.run(archives)
        [record] = archives.listed(live.name, 10)
        [file] = self.files(tmp_path)
        file.write_bytes(file.read_bytes() + b"x")
        assert archives.verify(record.id) is False
        assert archives.verify("no-such-archive") is None


class TestNothingIsDeletedWithoutAnArchive(ArchiveServer):
    def _kept(self, archives: Any, why: str) -> None:
        live = Live()
        report = live.run(archives)
        assert live.ids() == ["0", "1"], "rows were deleted without an archive"
        assert report.purged_count == 0
        assert report.skipped_due_to_archive_failure == 2
        assert why in report.errors[0]
        assert archives.listed(live.name, 10) == []

    def test_without_a_key(self, archives, store, set_env, tmp_path):
        set_env(ARCHIVE_KEYS_SETTING, "")
        self._kept(archives, f"{ARCHIVE_KEYS_SETTING} is not set")
        assert self.files(tmp_path) == []

    def test_without_a_store(self, archives, store, set_env):
        set_env(ARCHIVE_INSTANCE_SETTING, "")
        self._kept(archives, f"{ARCHIVE_INSTANCE_SETTING} is not set")

    def test_with_an_id_that_is_no_store(self, archives, store, set_env):
        set_env(ARCHIVE_INSTANCE_SETTING, str(uuid.uuid4()))
        self._kept(archives, "no cloud store")

    def test_in_a_store_the_cloud_abilities_can_reach(
        self, server, archives, store, set_env, tmp_path
    ):
        open_store = self._instance(server, tmp_path)
        set_env(ARCHIVE_INSTANCE_SETTING, str(open_store.id))
        self._kept(archives, "reserved_for is not audit_retention")
        assert self.files(tmp_path) == []

    def test_in_a_users_store(self, server, archives, store, set_env):
        from zephyrex.extensions.cloud.PRV_S3 import PRV_S3_Cloud

        user = create_user(server)
        theirs = provider_instance_as(
            server.app.state.model_registry,
            PRV_S3_Cloud.name,
            {"reserved_for": "audit_retention"},
            requester_id=user.id,
            scope="user",
        )
        set_env(ARCHIVE_INSTANCE_SETTING, str(theirs.id))
        self._kept(archives, "not the operator's own")

    def test_when_the_store_keeps_only_part(self, archives, store, monkeypatch):
        whole = PRV_LocalDisk_Cloud.upload

        async def cut(instance: Any, path: str, content: bytes) -> Any:
            return await whole(instance, path, content[:-1])

        monkeypatch.setattr(PRV_LocalDisk_Cloud, "upload", cut)
        self._kept(archives, "gave back something else")

    def test_when_the_record_cannot_be_written(self, archives, store, monkeypatch):
        def broken(self: Any, archive: Any) -> None:
            raise RuntimeError("database away")

        monkeypatch.setattr(CloudArchives, "_record", broken)
        self._kept(archives, "archive: RuntimeError")

    def test_when_one_row_is_too_large(self, archives, store, monkeypatch):
        monkeypatch.setattr("zephyrex.extensions.cloud.EXT_Cloud.MAX_UPLOAD_BYTES", 10)
        self._kept(archives, "larger than a store takes")

    def test_no_report_repeats_the_key(self, archives, store, monkeypatch):
        key = env(ARCHIVE_KEYS_SETTING).partition(":")[2]

        def loud(*_args: Any) -> bytes:
            raise RuntimeError(f"bad key {key}")

        monkeypatch.setattr(archive_module, "seal", loud)
        report = Live().run(archives)
        assert report.errors == ["archive: RuntimeError"]


class TestNoCloudAbilityReachesTheArchive(ArchiveServer):
    """The auditor's A5: refused by instance, whatever the path or grant."""

    @pytest.fixture
    def rotated(self, server: Any, store: Any, archives: Any) -> str:
        """The archive's store, put in the cloud extension's rotation by a
        mistaken operator, with an archive in it. Its path."""
        self._rotate(server, store)
        live = Live()
        live.run(archives)
        return str(archives.listed(live.name, 1)[0].path)

    @staticmethod
    def _rotate(server: Any, instance: Any) -> None:
        """Put ``instance`` in the rotation; None: empty it."""
        from zephyrex.logic.BLL_Providers import RotationProviderInstanceManager

        root = EXT_Cloud.root
        assert root is not None
        entries = RotationProviderInstanceManager(
            requester_id=env("ROOT_ID"), model_registry=server.app.state.model_registry
        )
        if instance is None:
            for entry in entries.list(rotation_id=root.target_id):
                entries.delete(id=entry.id)
            return
        entries.create(rotation_id=root.target_id, provider_instance_id=instance.id)

    async def test_an_agent_root_granted_them_gets_nothing(
        self, server, rotated, tmp_path
    ):
        from zephyrex.extensions.ai_agents.AbilityInvoker import AbilityInvoker
        from zephyrex.extensions.ai_agents.BLL_AI_Agents import AbilityGrant

        invoker = AbilityInvoker(
            model_registry=server.app.state.model_registry,
            requester_id=env("ROOT_ID"),
        )
        named = {"provider": PRV_LocalDisk_Cloud.name}
        spelled = (rotated, f"/{rotated}", f"./{rotated}".replace("/", "//"))
        calls = [("list_files", {**named, "folder": "audit-retention"})]
        calls += [("list_files", {**named, "folder": ""})]
        for path in spelled:
            calls += [
                ("download_file", {**named, "path": path}),
                ("delete_file", {**named, "path": path}),
            ]
        for tool, arguments in calls:
            allowed = {
                tool: AbilityGrant(
                    ability_id=tool,
                    name=tool,
                    extension="cloud",
                    granted_by=env("ROOT_ID"),
                )
            }
            assert invoker.is_allowed(tool, allowed), tool
            with pytest.raises(Exception) as refused:
                await invoker.invoke(tool, arguments, allowed)
            assert "503" in repr(refused.value) or "No " in str(refused.value)
        assert len(self.files(tmp_path)) == 1, "the archive was deleted"

    async def test_other_stores_go_on_and_uploads_pass_the_archive_by(
        self, server, rotated, tmp_path, tmp_path_factory
    ):
        open_folder = tmp_path_factory.mktemp("open")
        with pytest.raises(HTTPException) as none_left:
            await EXT_Cloud.upload_file("note.txt", b"note")
        assert none_left.value.status_code == 503
        self._rotate(server, self._instance(server, open_folder))
        try:
            for provider in (None, PRV_LocalDisk_Cloud.name):
                await EXT_Cloud.upload_file("note.txt", b"note", provider=provider)
            listed = await EXT_Cloud.list_files(PRV_LocalDisk_Cloud.name)
        finally:
            self._rotate(server, None)
        assert [entry["name"] for entry in listed] == ["note.txt"]
        assert len(self.files(tmp_path)) == 1

    async def test_clearing_the_mark_does_not_open_a_store_with_archives(
        self, server, store, rotated, archives, tmp_path
    ):
        settings = self._settings(server, env("ROOT_ID"))
        settings.delete(id=self._mark(server, store).id)
        with pytest.raises(HTTPException) as refused:
            await EXT_Cloud.download_file(PRV_LocalDisk_Cloud.name, rotated)
        assert refused.value.status_code == 503
        # Nor is anything archived there until it is marked again.
        live = Live()
        assert live.run(archives).purged_count == 0
        assert live.ids() == ["0", "1"]
        assert len(self.files(tmp_path)) == 1

    @staticmethod
    def _settings(server: Any, requester_id: str) -> Any:
        from zephyrex.logic.BLL_Providers import ProviderInstanceSettingManager

        return ProviderInstanceSettingManager(
            requester_id=requester_id, model_registry=server.app.state.model_registry
        )

    def _mark(self, server: Any, store: Any) -> Any:
        [mark] = self._settings(server, env("ROOT_ID")).list(
            provider_instance_id=str(store.id), key="reserved_for"
        )
        return mark

    def test_nobody_else_changes_the_mark(self, server, store):
        mark = self._mark(server, store)
        theirs = self._settings(server, create_user(server).id)
        for change in (
            lambda: theirs.update(id=mark.id, value=""),
            lambda: theirs.delete(id=mark.id),
            lambda: theirs.create(
                provider_instance_id=str(store.id), key="reserved_for", value=""
            ),
        ):
            with pytest.raises(HTTPException) as refused:
                change()
            assert refused.value.status_code in (403, 404)
        assert self._mark(server, store).value == "audit_retention"

    async def test_naming_the_instance_is_refused_too(self, store):
        with pytest.raises(HTTPException) as refused:
            await EXT_Cloud.rotate_among(
                [PRV_LocalDisk_Cloud.name], "list", "", instance_ids=[str(store.id)]
            )
        assert refused.value.status_code == 404


def test_an_app_without_the_extension_has_no_archive_stores() -> None:
    """The slot is the process's, the table the app's: another app's cloud
    calls must not fail on a table it never had."""

    class WithoutIt:
        @staticmethod
        def loaded_extension_names() -> List[str]:
            return ["cloud"]

    assert archive_module._archive_stores(WithoutIt()) == frozenset()


class TestWhoReadsThem:
    def test_only_the_operator_lists_and_verifies(self) -> None:
        live = Live()
        archives = MemoryArchives()
        service = live.service(archives)
        service.run_pass()
        for call in (
            lambda: service.archives(requester_id="someone"),
            lambda: service.verify_archive(
                archives.records[0].id, requester_id="someone"
            ),
        ):
            with pytest.raises(HTTPException) as refused:
                call()
            assert refused.value.status_code == 403
        [listed] = service.archives(requester_id=env("SYSTEM_ID"))
        assert listed["class_name"] == live.name
        assert service.verify_archive(listed["id"], requester_id=env("ROOT_ID"))
        with pytest.raises(HTTPException) as unknown:
            service.verify_archive("no-such-archive", requester_id=env("ROOT_ID"))
        assert unknown.value.status_code == 404

    def test_a_store_that_cannot_answer_is_no_verdict(self) -> None:
        class Away(MemoryArchives):
            def verify(self, archive_id: str) -> bool:
                raise RuntimeError("bucket-7")

        with pytest.raises(HTTPException) as away:
            Live().service(Away()).verify_archive("x", requester_id=env("ROOT_ID"))
        assert away.value.status_code == 503
        assert "bucket-7" not in str(away.value.detail)

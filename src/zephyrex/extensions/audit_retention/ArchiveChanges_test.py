# SPDX-License-Identifier: AGPL-3.0-or-later
"""Restoring and deleting an archive (threat note R1 to R9, 2026-12-30): who
was erased stays erased, held evidence is not deleted, only ROOT itself does
either, and neither happens unaudited."""

from __future__ import annotations

import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractExtensionProvider import agent_invocable
from zephyrex.extensions.ai_agents.AbilityInvoker import (
    AbilityAccessDenied,
    AbilityInvoker,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import AbilityGrant
from zephyrex.extensions.audit_retention.BLL_RetentionArchive import (
    AuditRetentionArchiveModel,
    CloudArchives,
    _archive_stores,
    live_accounts,
)
from zephyrex.extensions.audit_retention.BLL_RetentionArchive_test import (
    ArchiveServer,
)
from zephyrex.extensions.audit_retention.BLL_RetentionHolds import DatabaseHolds
from zephyrex.extensions.audit_retention.BLL_RetentionPolicy import RetentionPolicy
from zephyrex.extensions.audit_retention.BLL_RetentionService import (
    RetentionRegistration,
    RetentionService,
    make_retention_scheduled_service,
)
from zephyrex.extensions.audit_retention.EXT_AuditRetention import (
    RETENTION_SERVICE_ID_SETTING,
    EXT_AuditRetention,
)
from zephyrex.extensions.audit_retention.LegalHolds_test import (
    SERVICE_ID,
    RetentionServer,
)
from zephyrex.extensions.audit_retention.MemoryArchives import MemoryArchives
from zephyrex.extensions.audit_retention.MemoryHolds import MemoryHolds
from zephyrex.extensions.cloud.PRV_LocalDisk import PRV_LocalDisk_Cloud
from zephyrex.lib.Environment import env
from zephyrex.logic.AbstractService import ServiceRegistry
from zephyrex.logic.BLL_Auth.user import UserModel
from zephyrex.logic.RequestAuth import remember_authentication, request_auth_scope
from zephyrex.logic.RootAccess import db_for, root_delete
from zephyrex.testing.AbilityProbes import assert_abilities_flat
from zephyrex.testing.factories import create_user
from zephyrex.testing.WorldCopy import extension_tables

Row = Dict[str, Any]
WHEN = "2026-01-02T03:04:05"


class Case:
    """One class of audit rows, archived by a pass, and its service."""

    def __init__(
        self,
        *rows: Row,
        archives: Any = None,
        accounts: Optional[Callable[..., Any]] = None,
        restores: bool = True,
        **fields: Any,
    ) -> None:
        self.name = f"case/{uuid.uuid4().hex[:8]}"
        self.live: List[Row] = [
            {"id": str(n), "at": WHEN, **row} for n, row in enumerate(rows)
        ]
        self.events: List[Row] = []
        self.unaudited = ""
        self.holds = MemoryHolds()
        self.archives = archives if archives is not None else MemoryArchives()
        self.registration = RetentionRegistration(
            name=self.name,
            policy=RetentionPolicy(window="30d", archive_to="cloud"),
            expired_query=lambda _cutoff: list(self.live),
            delete=self._delete,
            restore=self._restore if restores else None,
            **fields,
        )
        self.service = RetentionService(
            [self.registration],
            audit_emit=self._emit,
            holds=self.holds,
            archives=self.archives,
            accounts=accounts or (lambda ids: ids - {"gone"}),
        )
        [report] = self.service.run_pass()
        assert report.errors == [] and self.live == []
        self.id = str(report.archives[0]["id"])
        self.events.clear()

    def _delete(self, rows: Any) -> int:
        self.live = []
        return len(rows)

    def _restore(self, rows: Any) -> int:
        there = {row["id"] for row in self.live}
        new = [row for row in rows if row["id"] not in there]
        self.live += new
        return len(new)

    def _emit(self, event: Row) -> None:
        if self.unaudited and event["event_class"] == self.unaudited:
            raise RuntimeError("audit store away")
        self.events.append(event)

    def hold(self) -> None:
        self.holds.place(self.name, "case-1", "root")

    def act(self, what: str, who: str = "") -> Row:
        change = getattr(self.service, f"{what}_archive")
        done: Row = change(
            self.id, reason="court order", requester_id=who or env("ROOT_ID")
        )
        return done

    def refused(self, what: str, status: int, who: str = "") -> str:
        with pytest.raises(HTTPException) as refusal:
            self.act(what, who)
        assert refusal.value.status_code == status, refusal.value.detail
        return str(refusal.value.detail)

    def classes(self) -> List[str]:
        return [event["event_class"] for event in self.events]

    def there(self) -> bool:
        return self.service.verify_archive(self.id, requester_id=env("ROOT_ID"))


class TestRestoring:
    def test_rows_come_back_as_they_were_and_only_once(self) -> None:
        case = Case({"user_id": "ann"}, {"user_id": None})
        case.hold()
        done = case.act("restore")
        assert case.live == [
            {"id": "0", "at": WHEN, "user_id": "ann"},
            {"id": "1", "at": WHEN, "user_id": None},
        ]
        assert (done["rows"], done["restored"], done["dropped"]) == (2, 2, 0)
        assert case.act("restore")["restored"] == 0
        assert len(case.live) == 2 and case.there()

    def test_who_is_gone_does_not_come_back(self) -> None:
        case = Case(
            {"user_id": "gone"},
            {"user_id": "ann", "created_by_user_id": "gone"},
            {"user_id": "ann", "resource_type": "user", "resource_id": "gone"},
            {"user_id": "ann", "sent_to": "gone"},
            {"user_id": "ann"},
            user_columns=("sent_to",),
        )
        case.hold()
        done = case.act("restore")
        assert [row["id"] for row in case.live] == ["4"]
        assert (done["restored"], done["dropped"]) == (1, 4)
        assert "gone" not in str(case.events)

    def test_a_held_users_rows_come_back_though_the_account_is_gone(self) -> None:
        case = Case({"user_id": "gone"})
        case.hold()
        case.holds.users = frozenset({"gone"})
        assert case.act("restore")["restored"] == 1

    def test_a_row_that_names_nobody_is_dropped_unless_its_class_never_does(self):
        unknown, nobody = Case({"n": 1}), Case({"n": 1}, names_users=False)
        for case, back in ((unknown, 0), (nobody, 1)):
            case.hold()
            assert case.act("restore")["restored"] == back

    def test_only_into_a_held_class_that_can(self) -> None:
        case = Case({"user_id": "ann"})
        assert "legal hold" in case.refused("restore", 409)
        assert case.events == [] and case.live == []
        cannot = Case({"user_id": "ann"}, restores=False)
        cannot.hold()
        assert "no way to restore" in cannot.refused("restore", 409)

    def test_nothing_when_the_accounts_or_holds_cannot_be_read(self, monkeypatch):
        def away(*_args: Any) -> Any:
            raise RuntimeError("database away")

        case = Case({"user_id": "ann"}, accounts=away)
        case.hold()
        assert "accounts cannot be read" in case.refused("restore", 503)
        monkeypatch.setattr(case.holds, "deleting", away)
        for what in ("restore", "delete"):
            assert "legal holds cannot be read" in case.refused(what, 503)
        assert case.live == [] and case.events == [] and case.there()

    def test_a_failed_restore_is_audited_as_one(self, monkeypatch) -> None:
        case = Case({"user_id": "ann"})
        case.hold()

        def full(_rows: Any) -> int:
            raise RuntimeError("secret words")

        object.__setattr__(case.registration, "restore", full)
        with pytest.raises(RuntimeError):
            case.act("restore")
        assert case.classes() == [
            "retention_archive_restore",
            "retention_archive_restore_failed",
        ]
        first, second = case.events
        assert first["event_id"] == second["event_id"]
        assert second["failure"] == "RuntimeError"
        assert "secret words" not in str(case.events)


class TestDeleting:
    def test_the_file_goes_and_is_told_deleted_from_then_on(self) -> None:
        case = Case({"user_id": "ann"})
        done = case.act("delete")
        assert done["deleted"] is True
        assert case.classes() == [
            "retention_archive_delete",
            "retention_archive_deleted",
        ]
        assert {event["event_id"] for event in case.events} == {done["event_id"]}
        assert case.events[0]["reason"] == "court order"
        case.hold()
        for what in ("delete", "restore", "verify"):
            if what == "verify":
                with pytest.raises(HTTPException) as refusal:
                    case.there()
                assert refusal.value.status_code == 409
            else:
                case.refused(what, 409)
        assert case.service.archives(requester_id=env("ROOT_ID")) == []

    def test_a_held_class_keeps_its_archives(self) -> None:
        case = Case({"user_id": "ann"})
        case.hold()
        assert "under a legal hold" in case.refused("delete", 409)
        assert case.there() and case.events == []

    @pytest.mark.parametrize("row", [{"user_id": "bo"}, {"n": 1}])
    def test_a_held_users_rows_keep_the_file(self, row: Row) -> None:
        case = Case({"user_id": "ann"}, row)
        case.holds.users = frozenset({"bo"})
        case.refused("delete", 409)
        assert case.there() and case.events == []
        case.holds.users = frozenset()
        assert case.act("delete")["deleted"]

    def test_a_class_no_longer_registered_is_left_alone(self) -> None:
        case = Case({"user_id": "ann"})
        case.service._registrations = []
        for what in ("delete", "restore"):
            assert "not registered" in case.refused(what, 409)
        assert case.there()


@pytest.mark.parametrize("what", ["restore", "delete"])
class TestBoth:
    def _case(self, what: str) -> Case:
        case = Case({"user_id": "ann"})
        if what == "restore":
            case.hold()
        return case

    def test_nothing_happens_unaudited(self, what: str) -> None:
        case = self._case(what)
        case.unaudited = f"retention_archive_{what}"
        assert "could not be audited" in case.refused(what, 503)
        assert case.live == [] and case.there()

    def test_only_root(self, what: str) -> None:
        case = self._case(what)
        for who in (env("SYSTEM_ID"), "someone"):
            case.refused(what, 403, who)
        with request_auth_scope():
            remember_authentication("session", 1.0)
            case.refused(what, 403)
        assert case.live == [] and case.there() and case.events == []

    def test_an_unknown_archive_is_404(self, what: str) -> None:
        case = self._case(what)
        case.id = "no-such-archive"
        case.refused(what, 404)


class TestInTheCloudStore(ArchiveServer):
    @pytest.fixture
    def case(self, archives: CloudArchives, store: Any) -> Case:
        return Case({"user_id": "ann"}, archives=archives)

    def _record(self, server: Any, case: Case) -> Any:
        registry = server.app.state.model_registry
        db = db_for(AuditRetentionArchiveModel, registry)
        session = registry.DB.session()
        try:
            row = session.get(db, case.id)
            session.expunge(row)
            return row
        finally:
            session.close()

    async def test_every_ability_reads_the_same_however_many_holds_there_are(
        self, server, case, set_env
    ) -> None:
        """The copies are holds and archives of the same class: the class's
        latest hold is shown, however often it was held before."""
        root, retention = env("ROOT_ID"), EXT_AuditRetention
        registry = server.app.state.model_registry
        service = RetentionService(
            [case.registration],
            holds=DatabaseHolds(lambda: registry),
            archives=case.archives,
        )
        service.place_legal_hold(case.name, reason="case-1", requester_id=root)
        scheduled: Any = make_retention_scheduled_service(
            service_id=SERVICE_ID, interval_seconds=86400, registrations=[]
        )
        scheduled.retention_service = service
        ServiceRegistry.register(SERVICE_ID, scheduled)
        set_env(RETENTION_SERVICE_ID_SETTING, SERVICE_ID)
        metadata = registry.database_manager.Base.metadata
        try:
            await assert_abilities_flat(
                {
                    "audit_retention.retention_policy": lambda: (
                        retention.retention_policy(root)
                    ),
                    "audit_retention.legal_hold": lambda: retention.legal_hold(root),
                    "audit_retention.retention_archive": lambda: (
                        retention.retention_archive(
                            root, action="verify", archive_id=case.id
                        )
                    ),
                },
                registry.database_manager.engine,
                [
                    metadata.tables["provider_instances"],
                    metadata.tables["provider_instance_settings"],
                    *extension_tables(metadata, "audit_retention"),
                ],
            )
        finally:
            ServiceRegistry._services.pop(SERVICE_ID, None)

    def test_a_file_comes_back_from_the_store(self, case, tmp_path) -> None:
        case.hold()
        assert case.act("restore")["restored"] == 1
        assert case.live == [{"id": "0", "at": WHEN, "user_id": "ann"}]
        assert len(self.files(tmp_path)) == 1

    def test_a_deleted_file_leaves_its_record(self, server, case, store, tmp_path):
        registry = server.app.state.model_registry
        assert str(store.id) in _archive_stores(registry)
        case.act("delete")
        assert self.files(tmp_path) == []
        record = self._record(server, case)
        assert record.file_deleted_at and record.deletion_started_at
        assert record.file_deleted_by_user_id == env("ROOT_ID")
        assert record.deletion_reason == "court order"
        # privacy purges rows with deleted_at, and this one stays.
        assert record.deleted_at is None
        assert str(store.id) not in _archive_stores(registry)

    def test_a_changed_file_is_neither_restored_nor_deleted(self, case, tmp_path):
        [file] = self.files(tmp_path)
        file.write_bytes(file.read_bytes() + b"x")
        case.hold()
        assert "not what was stored" in case.refused("restore", 503)
        case.refused("delete", 503)
        assert case.live == [] and self.files(tmp_path) == [file]

    def test_a_deletion_the_store_did_not_confirm_shows_and_is_tried_again(
        self, case, archives, tmp_path, monkeypatch
    ) -> None:
        async def away(*_args: Any) -> None:
            raise RuntimeError("bucket acme-secret away")

        with monkeypatch.context() as patched:
            patched.setattr(PRV_LocalDisk_Cloud, "delete", away)
            detail = case.refused("delete", 503)
        assert "acme-secret" not in detail + str(case.events)
        assert case.classes()[-1] == "retention_archive_delete_failed"
        [listed] = case.service.archives(
            requester_id=env("ROOT_ID"), class_name=case.name
        )
        assert listed["deletion_started_at"] and not listed["file_deleted_at"]
        assert len(self.files(tmp_path)) == 1
        assert case.act("delete")["deleted"] and self.files(tmp_path) == []

    def test_live_accounts_are_those_not_deleted(self, server) -> None:
        registry = server.app.state.model_registry
        here, deleted = create_user(server), create_user(server)
        root_delete(UserModel, registry, where=lambda db: [db.id == str(deleted.id)])
        purged = str(uuid.uuid4())
        asked = frozenset({str(here.id), str(deleted.id), purged})
        assert live_accounts(asked, registry) == {str(here.id)}
        assert live_accounts(frozenset(), registry) == frozenset()


class TestTheRoutesAndTheAbility(RetentionServer):
    @pytest.fixture
    def served(self, server: Any) -> Tuple[Case, str]:
        """An archived class of the server's own service, and its path."""
        case = Case({"user_id": "ann"})
        scheduled: Any = make_retention_scheduled_service(
            service_id=SERVICE_ID,
            interval_seconds=86400,
            registrations=[case.registration],
        )
        scheduled.retention_service = case.service
        ServiceRegistry.register(SERVICE_ID, scheduled)
        return case, f"/admin/retention/archive/{case.id}"

    def test_roots_key_restores_and_deletes(self, server, served) -> None:
        case, path = served
        root = {"X-API-Key": env("ROOT_API_KEY")}
        body = {"reason": "court order"}
        case.hold()
        restored = server.post(f"{path}/restore", json=body, headers=root)
        assert restored.status_code == 200, restored.text
        assert restored.json()["restored"] == 1
        case.holds.release(case.name, "closed", "root")
        deleted = server.post(f"{path}/delete", json=body, headers=root)
        assert deleted.status_code == 200, deleted.text

    def test_nobody_else_does(self, server, served, set_env) -> None:
        case, path = served
        key = f"system-{uuid.uuid4()}"
        set_env("SYSTEM_API_KEY", key)
        user = create_user(server)
        for headers, status in (
            ({}, 401),
            ({"Authorization": f"Bearer {user.jwt}"}, 403),
            ({"X-API-Key": key}, 403),
        ):
            for what in ("restore", "delete"):
                answer = server.post(
                    f"{path}/{what}", json={"reason": "x"}, headers=headers
                )
                assert answer.status_code == status, answer.text
        for body in ({}, {"reason": ""}, {"reason": "x", "force": True}):
            answer = server.post(
                f"{path}/delete",
                json=body,
                headers={"X-API-Key": env("ROOT_API_KEY")},
            )
            assert answer.status_code == 422, answer.text
        assert case.there() and case.events == []

    async def test_the_ability_is_roots_and_never_an_agents(self, server, served):
        case, _ = served
        ability = EXT_AuditRetention.retention_archive
        assert not agent_invocable(ability)
        allowed = {
            "retention_archive": AbilityGrant(
                ability_id="retention_archive",
                name="retention_archive",
                extension="audit_retention",
                granted_by=env("ROOT_ID"),
            )
        }
        invoker = AbilityInvoker(
            model_registry=server.app.state.model_registry,
            requester_id=env("ROOT_ID"),
        )
        for action in ("delete", "restore"):
            arguments = {"action": action, "archive_id": case.id, "reason": "x"}
            with pytest.raises(AbilityAccessDenied):
                await invoker.invoke("retention_archive", arguments, allowed)
            with pytest.raises(HTTPException) as refusal:
                await ability(env("SYSTEM_ID"), **arguments)
            assert refusal.value.status_code == 403
            with pytest.raises(HTTPException) as unsaid:
                await ability(env("ROOT_ID"), action, archive_id=case.id)
            assert unsaid.value.status_code == 422
        assert case.there() and case.events == []
        done = await ability(
            env("ROOT_ID"), "delete", archive_id=case.id, reason="court order"
        )
        assert done["deleted"] is True

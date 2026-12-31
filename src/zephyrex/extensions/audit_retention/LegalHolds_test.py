# SPDX-License-Identifier: AGPL-3.0-or-later
"""Legal holds on audit classes, in the database every worker shares, and who
may place, read and release them (Security Auditor, 2026-12-30)."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from zephyrex.extensions.AbstractExtensionProvider import agent_invocable
from zephyrex.extensions.audit_retention.BLL_RetentionHolds import (
    AuditRetentionHoldModel,
    DatabaseHolds,
)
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
from zephyrex.extensions.audit_retention.MemoryArchives import MemoryArchives
from zephyrex.extensions.audit_retention.MemoryHolds import MemoryHolds
from zephyrex.extensions.oauth_provider.EP_OAuthProvider_test import OAuthFlows
from zephyrex.lib.Environment import env, refresh_settings
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractService import ServiceRegistry
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.logic.RequestAuth import remember_authentication, request_auth_scope
from zephyrex.logic.RootAccess import db_for
from zephyrex.testing.factories import create_user

SERVICE_ID = "legal-holds-test"
HOLD = "/admin/retention/legal-hold"
RELEASE = f"{HOLD}/release"

Row = Dict[str, Any]


class Rows:
    """A class of audit rows, all of them expired."""

    def __init__(self, *rows: Row) -> None:
        self.name = f"class-{uuid.uuid4().hex[:8]}"
        self.rows: List[Row] = list(rows) or [{"id": "1", "user_id": "someone"}]

    def delete(self, rows: Sequence[Row]) -> int:
        gone = {row["id"] for row in rows}
        self.rows = [row for row in self.rows if row["id"] not in gone]
        return len(gone)

    def ids(self) -> List[str]:
        return [row["id"] for row in self.rows]

    def registration(
        self, declared: Optional[str] = None, **fields: Any
    ) -> RetentionRegistration:
        return RetentionRegistration(
            name=self.name,
            policy=fields.pop("policy", None)
            or RetentionPolicy(window="30d", legal_hold=declared),
            expired_query=lambda _cutoff: list(self.rows),
            delete=self.delete,
            **fields,
        )


def _naming(who: str) -> Callable[[], str]:
    """An ``admin_check`` that lets anyone in as ``who``."""
    return lambda: who


class RetentionServer(OAuthFlows):
    extension_class: Any = EXT_AuditRetention
    with_optional_extensions = (
        "privacy",
        "auth_api_keys",
        "oauth_provider",
        "ai_agents",
    )

    @pytest.fixture(scope="module", autouse=True)
    def configured_retention(self) -> Iterator[None]:
        """Set before the server is built: the routes are mounted then."""
        patch = pytest.MonkeyPatch()
        patch.setenv(RETENTION_SERVICE_ID_SETTING, SERVICE_ID)
        refresh_settings()
        yield
        ServiceRegistry._services.pop(SERVICE_ID, None)
        patch.undo()
        refresh_settings()

    @pytest.fixture(autouse=True)
    def fresh_counts(self) -> None:
        reset_rate_limit_counts()

    @staticmethod
    def worker(server: Any, *registrations: RetentionRegistration, **options: Any):
        """The service as one worker of the server builds it."""
        registry = server.app.state.model_registry
        return RetentionService(
            registrations, holds=DatabaseHolds(lambda: registry), **options
        )

    @staticmethod
    def stored(server: Any, class_name: str) -> int:
        registry = server.app.state.model_registry
        db = db_for(AuditRetentionHoldModel, registry)
        session = registry.DB.session()
        try:
            return int(
                session.execute(
                    select(func.count())
                    .select_from(db)
                    .where(db.class_name == class_name)
                ).scalar_one()
            )
        finally:
            session.close()


class TestHoldsAreEveryWorkers(RetentionServer):
    def test_a_hold_put_back_on_one_worker_holds_on_the_other(self, server):
        """F1: the release was one process's memory, so the worker that had
        seen the release still deleted after another put the hold back."""
        rows = Rows()
        root = env("ROOT_ID")
        one = self.worker(server, rows.registration("case-1"))
        two = self.worker(server, rows.registration("case-1"))
        one.release_legal_hold(rows.name, reason="closed", requester_id=root)
        assert one.is_released(rows.name) and two.is_released(rows.name)
        two.reengage_legal_hold(rows.name, requester_id=root)
        [report] = one.run_pass()
        assert report.skipped_due_to_legal_hold == 1 and report.purged_count == 0
        assert rows.ids() == ["1"]

    def test_a_release_is_kept_over_a_restart_and_lets_the_pass_delete(self, server):
        rows = Rows()
        before = self.worker(server, rows.registration("case-1"))
        before.release_legal_hold(
            rows.name, reason="closed", requester_id=env("ROOT_ID")
        )
        [report] = self.worker(server, rows.registration("case-1")).run_pass()
        assert report.errors == [] and report.purged_count == 1
        assert rows.ids() == []

    def test_a_deploy_that_drops_a_declared_hold_releases_nothing(self, server):
        rows = Rows()
        self.worker(server, rows.registration("case-1")).run_pass()
        [report] = self.worker(server, rows.registration(None)).run_pass()
        assert report.skipped_due_to_legal_hold == 1
        assert rows.ids() == ["1"]

    def test_the_scheduled_service_records_declared_holds_when_it_starts(self, server):
        rows = Rows()
        registry = server.app.state.model_registry
        scheduled = make_retention_scheduled_service(
            service_id=f"start-{rows.name}",
            interval_seconds=86400,
            registrations=[rows.registration("case-1")],
            holds=DatabaseHolds(lambda: registry),
        )
        scheduled.start()
        scheduled.stop()
        assert self.stored(server, rows.name) == 1

    def test_a_new_reason_in_code_is_a_new_hold(self, server):
        rows = Rows()
        root = env("ROOT_ID")
        first = self.worker(server, rows.registration("case-1"))
        first.release_legal_hold(rows.name, reason="closed", requester_id=root)
        assert self.worker(server, rows.registration("case-1")).is_released(rows.name)
        again = self.worker(server, rows.registration("case-2"))
        assert not again.is_released(rows.name)
        [report] = again.run_pass()
        assert report.skipped_due_to_legal_hold == 1

    def test_a_hold_applies_to_its_class_once_it_registers_again(self, server):
        rows = Rows()
        root = env("ROOT_ID")
        self.worker(server, rows.registration()).place_legal_hold(
            rows.name, reason="subpoena", requester_id=root
        )
        without = self.worker(server)
        [listed] = [
            hold
            for hold in without.legal_holds(requester_id=root)
            if hold["class_name"] == rows.name
        ]
        assert listed["held"] and not listed["registered"]
        [report] = self.worker(server, rows.registration()).run_pass()
        assert report.skipped_due_to_legal_hold == 1 and rows.ids() == ["1"]

    def test_a_hold_put_back_is_seen_by_the_last_read_too(self, server, monkeypatch):
        """The class has a released hold and one in place. A pass that takes
        it for released still keeps its rows: it asks again right before."""
        rows = Rows()
        root = env("ROOT_ID")
        service = self.worker(server, rows.registration("case-1"))
        service.release_legal_hold(rows.name, reason="closed", requester_id=root)
        service.reengage_legal_hold(rows.name, requester_id=root)
        assert self.stored(server, rows.name) == 2
        monkeypatch.setattr(DatabaseHolds, "latest", lambda _holds: {})
        [report] = service.run_pass()
        assert report.errors == [] and report.skipped_due_to_legal_hold == 1
        assert report.purged_count == 0 and rows.ids() == ["1"]

    def test_when_the_last_read_fails_nothing_is_deleted(self, server, monkeypatch):
        rows = Rows()
        service = self.worker(server, rows.registration())

        def away(_holds: Any) -> Any:
            raise RuntimeError("database away")

        with monkeypatch.context() as patched:
            patched.setattr(DatabaseHolds, "_classes_held", away)
            [report] = service.run_pass()
        assert "database away" in report.errors[0]
        assert report.purged_count == 0 and rows.ids() == ["1"]
        [report] = service.run_pass()
        assert report.errors == [] and rows.ids() == []

    def test_a_release_fills_its_row_and_putting_back_adds_one(self, server):
        rows = Rows()
        root = env("ROOT_ID")
        service = self.worker(server, rows.registration())
        service.place_legal_hold(rows.name, reason="subpoena", requester_id=root)
        with pytest.raises(HTTPException) as twice:
            service.place_legal_hold(rows.name, reason="again", requester_id=root)
        assert twice.value.status_code == 409
        service.release_legal_hold(rows.name, reason="closed", requester_id=root)
        with pytest.raises(HTTPException) as gone:
            service.release_legal_hold(rows.name, reason="again", requester_id=root)
        assert gone.value.status_code == 404
        service.reengage_legal_hold(rows.name, requester_id=root)
        registry = server.app.state.model_registry
        holds = DatabaseHolds(lambda: registry)
        assert holds.latest()[rows.name].in_place
        assert self.stored(server, rows.name) == 2
        service.release_legal_hold(rows.name, reason="settled", requester_id=root)
        last = holds.latest()[rows.name]
        assert (last.release_reason, last.released_by) == ("settled", root)
        db = db_for(AuditRetentionHoldModel, registry)
        session = registry.DB.session()
        try:
            reasons = session.execute(
                select(db.release_reason)
                .where(db.class_name == rows.name)
                .order_by(db.created_at)
            ).scalars()
            assert list(reasons) == ["closed", "settled"]
        finally:
            session.close()

    def test_no_generic_route_reaches_the_table(self, server):
        paths = " ".join(server.get("/openapi.json").json()["paths"])
        assert "/v1/user" in paths, "the walk reached no route"
        assert "retention_hold" not in paths.replace("-", "_")
        schema = server.post(
            "/graphql",
            json={"query": "{ __schema { types { name } } }"},
            headers={"X-API-Key": env("ROOT_API_KEY")},
        ).text.lower()
        assert "user" in schema, schema
        assert "retentionhold" not in schema


class TestAHeldUsersRowsAreKept(RetentionServer):
    def test_the_rows_that_name_them_as_actor_or_subject(self, server):
        """F6: a pass deleted the audit rows of a user under a privacy hold."""
        from zephyrex.extensions.privacy.BLL_Retention import place_hold, release_hold

        registry = server.app.state.model_registry
        root = env("ROOT_ID")
        held = create_user(server).id
        rows = Rows(
            {"id": "actor", "user_id": held},
            {"id": "author", "user_id": None, "created_by_user_id": held},
            {
                "id": "subject",
                "user_id": "other",
                "resource_type": "user",
                "resource_id": held,
            },
            {"id": "own column", "user_id": "other", "patient": held},
            {"id": "names nobody it could say", "note": "x"},
            {
                "id": "same id, another kind",
                "user_id": "other",
                "resource_type": "team",
                "resource_id": held,
            },
            {"id": "other", "user_id": "other"},
        )
        service = self.worker(server, rows.registration(user_columns=("patient",)))
        place_hold(registry, held, "subpoena", root)
        try:
            [report] = service.run_pass()
        finally:
            release_hold(registry, held, "closed", root)
        assert report.errors == []
        assert (report.purged_count, report.skipped_due_to_user_hold) == (2, 5)
        assert rows.ids() == [
            "actor",
            "author",
            "subject",
            "own column",
            "names nobody it could say",
        ]
        service.run_pass()
        assert rows.ids() == [], "released, they go as any other"


class TestWhatThePassDoesWhenItCannotTell:
    def test_holds_that_cannot_be_read_delete_nothing(self):
        class Unreadable(MemoryHolds):
            def latest(self) -> Any:
                raise RuntimeError("database away")

        rows = Rows()
        [report] = RetentionService(
            [rows.registration()], holds=Unreadable()
        ).run_pass()
        assert report.purged_count == 0 and rows.ids() == ["1"]
        assert "database away" in report.errors[0]

    def test_with_no_app_to_read_holds_from_nothing_is_deleted(self):
        rows = Rows()
        [report] = RetentionService(
            [rows.registration()], holds=DatabaseHolds(lambda: None)
        ).run_pass()
        assert report.purged_count == 0 and rows.ids() == ["1"]
        assert report.errors

    def test_a_hold_placed_while_the_rows_are_archived_keeps_them(self):
        rows = Rows()
        holds = MemoryHolds()

        def placed_meanwhile() -> None:
            holds.place(rows.name, "subpoena", "root")

        [report] = RetentionService(
            [
                rows.registration(
                    policy=RetentionPolicy(window="30d", archive_to="s3://audit/")
                )
            ],
            holds=holds,
            archives=MemoryArchives(before=placed_meanwhile),
        ).run_pass()
        assert report.archived_count == 1 and report.purged_count == 0
        assert rows.ids() == ["1"]

    def test_a_hold_stands_when_its_audit_event_fails(self):
        def broken(_payload: Any) -> None:
            raise RuntimeError("audit pipe broke")

        rows = Rows()
        service = RetentionService(
            [rows.registration()], holds=MemoryHolds(), audit_emit=broken
        )
        service.place_legal_hold(
            rows.name, reason="subpoena", requester_id=env("ROOT_ID")
        )
        [report] = service.run_pass()
        assert report.skipped_due_to_legal_hold == 1 and rows.ids() == ["1"]


class TestWhoMayDoWhat(RetentionServer):
    """Release is ROOT's alone, and only ROOT itself: its configured key, or
    server code outside any request."""

    @pytest.fixture
    def held(self, server: Any) -> Tuple[Rows, List[Dict[str, Any]]]:
        """A held class of the server's own retention service, and what that
        service audits."""
        rows = Rows()
        events: List[Dict[str, Any]] = []
        registry = server.app.state.model_registry
        scheduled = make_retention_scheduled_service(
            service_id=SERVICE_ID,
            interval_seconds=86400,
            registrations=[rows.registration("case-1")],
            audit_emit=events.append,
            holds=DatabaseHolds(lambda: registry),
        )
        ServiceRegistry.register(SERVICE_ID, scheduled)
        scheduled.retention_service.record_declared_holds()
        return rows, events

    @staticmethod
    def _body(rows: Rows) -> Dict[str, str]:
        return {"registration_name": rows.name, "reason": "closed"}

    def _refused(self, server: Any, rows: Rows, headers: Dict[str, str]) -> int:
        """A release with ``headers`` is refused and the hold stays."""
        answer = server.post(RELEASE, json=self._body(rows), headers=headers)
        assert answer.status_code in (401, 403), answer.text
        scheduled: Any = ServiceRegistry.get(SERVICE_ID)
        assert not scheduled.retention_service.is_released(rows.name)
        return int(answer.status_code)

    def test_roots_configured_key_releases_and_is_never_recorded(self, server, held):
        rows, events = held
        key = env("ROOT_API_KEY")
        logged: List[str] = []
        sink = logger.add(logged.append, level=logging.DEBUG, format="{message}")
        try:
            released = server.post(
                RELEASE, json=self._body(rows), headers={"X-API-Key": key}
            )
        finally:
            logger.remove(sink)
        assert released.status_code == 200, released.text
        event = events[-1]
        assert event["event_class"] == "retention_legal_hold_release"
        assert event["requester_id"] == env("ROOT_ID")
        assert key not in repr(events) + "".join(logged) + released.text

    def test_roots_key_as_a_bearer_token_is_the_same_key(self, server, held):
        rows, _ = held
        released = server.post(
            RELEASE,
            json=self._body(rows),
            headers={"Authorization": f"Bearer {env('ROOT_API_KEY')}"},
        )
        assert released.status_code == 200, released.text

    def test_systems_key_reads_and_places_but_does_not_release(
        self, server, held, set_env
    ):
        rows, _ = held
        key = f"system-{uuid.uuid4()}"
        set_env("SYSTEM_API_KEY", key)
        headers = {"X-API-Key": key}
        assert self._refused(server, rows, headers) == 403
        holds = server.get(HOLD, headers=headers)
        assert holds.status_code == 200, holds.text
        policies = server.get("/admin/retention/policy", headers=headers).json()
        assert policies["policies"] == [
            {
                "class_name": rows.name,
                "window": "30d",
                "archives": False,
                "held": True,
            }
        ]
        released = server.post(
            RELEASE,
            json=self._body(rows),
            headers={"X-API-Key": env("ROOT_API_KEY")},
        )
        assert released.status_code == 200, released.text
        placed = server.post(HOLD, json=self._body(rows), headers=headers)
        assert placed.status_code == 201, placed.text

    def test_an_issued_key_does_not_release_even_roots_own(self, server, held):
        from zephyrex.extensions.auth_api_keys.BLL_Auth_APIKeys import APIKeyManager

        rows, _ = held
        root = env("ROOT_ID")
        issued = APIKeyManager(
            requester_id=root, model_registry=server.app.state.model_registry
        ).issue_key(name="root's program", user_id=root)
        self._refused(server, rows, {"X-API-Key": issued.key})

    def test_a_session_does_not_release_even_one_for_root(self, server, held):
        rows, _ = held
        token = UserManager.generate_jwt_token(
            user_id=env("ROOT_ID"),
            email="root@example.test",
            model_registry=server.app.state.model_registry,
        )
        self._refused(server, rows, {"Authorization": f"Bearer {token}"})
        user = create_user(server)
        assert (
            self._refused(server, rows, {"Authorization": f"Bearer {user.jwt}"}) == 403
        )

    def test_an_oauth_access_token_does_not_release(self, server, held, admin_a):
        rows, _ = held
        client = self.register(server, admin_a)
        token = self.tokens(server, client, create_user(server))["access_token"]
        self._refused(server, rows, {"Authorization": f"Bearer {token}"})

    def test_an_agents_key_does_not_release(self, server, held, admin_a):
        from zephyrex.extensions.ai_agents.BLL_AI_Agents import AgentManager

        rows, _ = held
        agent = AgentManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        ).create(name=f"Agent {uuid.uuid4()}")
        issued = server.post(
            "/v1/auth/api-keys/issue",
            json={"name": "program", "limited_to": f"agent:{agent.id}"},
            headers={"Authorization": f"Bearer {admin_a.jwt}"},
        )
        assert issued.status_code == 200, issued.text
        self._refused(server, rows, {"X-API-Key": issued.json()["key"]})

    @pytest.mark.parametrize(
        "asserted",
        [
            {"Remote-User": "root", "Remote-Email": "root@example.test"},
            {"X-Forwarded-User": "root", "X-Forwarded-Email": "root@example.test"},
            {"X-SSL-Client-Cert": "root", "X-SSL-Client-Verify": "SUCCESS"},
        ],
        ids=["forward-auth", "proxy-auth", "x509"],
    )
    def test_a_proxys_word_that_it_is_root_does_not_release(
        self, server, held, asserted
    ):
        """What those sign-ins make of ROOT's email is their own suites'
        (``test_no_trusted_email_reaches_an_internal_account``): no session.
        Here, their headers on the release itself."""
        rows, _ = held
        assert self._refused(server, rows, asserted) == 401
        user = create_user(server)
        signed_in = {"Authorization": f"Bearer {user.jwt}", **asserted}
        assert self._refused(server, rows, signed_in) == 403

    def test_a_permissive_admin_check_does_not_let_a_release_through(
        self, server, held
    ):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from zephyrex.extensions.audit_retention.EP_Retention_Admin import (
            create_retention_admin_router,
        )

        rows, _ = held
        service = ServiceRegistry.get(SERVICE_ID).retention_service

        async def someone_elses_request(request: Any, call_next: Any) -> Any:
            with request_auth_scope():
                remember_authentication("session", 1.0)
                return await call_next(request)

        for who in (env("ROOT_ID"), env("SYSTEM_ID"), "anyone"):
            for signed_in in (False, True):
                app = FastAPI()
                if signed_in:
                    app.middleware("http")(someone_elses_request)
                app.include_router(
                    create_retention_admin_router(
                        retention_service=service,
                        admin_check=_naming(who),
                    )
                )
                answer = TestClient(app).post(RELEASE, json=self._body(rows))
                assert answer.status_code == 403, (who, signed_in, answer.text)
        assert not service.is_released(rows.name)

    async def test_code_in_another_persons_request_cannot_name_root(self, held):
        rows, _ = held
        with request_auth_scope():
            remember_authentication("session", 1.0)
            with pytest.raises(HTTPException) as refused:
                await EXT_AuditRetention.legal_hold(
                    env("ROOT_ID"), "release", rows.name, "closed"
                )
        assert refused.value.status_code == 403
        [hold] = [
            hold
            for hold in await EXT_AuditRetention.legal_hold(env("ROOT_ID"))
            if hold["class_name"] == rows.name
        ]
        assert hold["held"]

    async def test_the_abilities_are_the_operators_and_no_agents(self, held):
        rows, _ = held
        for method in (
            EXT_AuditRetention.retention_policy,
            EXT_AuditRetention.legal_hold,
        ):
            assert not agent_invocable(method)
        for call in (
            EXT_AuditRetention.retention_policy("someone"),
            EXT_AuditRetention.legal_hold("someone"),
            EXT_AuditRetention.legal_hold("someone", "place", rows.name, "x"),
            EXT_AuditRetention.legal_hold("someone", "release", rows.name, "x"),
            EXT_AuditRetention.legal_hold(
                env("SYSTEM_ID"), "release", rows.name, "closed"
            ),
        ):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 403
        await EXT_AuditRetention.legal_hold(
            env("ROOT_ID"), "release", rows.name, "closed"
        )
        [policy] = await EXT_AuditRetention.retention_policy(env("SYSTEM_ID"))
        assert policy["class_name"] == rows.name and not policy["held"]

    async def test_an_action_says_what_it_needs(self, held):
        rows, _ = held
        for arguments in (
            ("erase",),
            ("place",),
            ("place", rows.name),
            ("release", rows.name, ""),
            ("release", rows.name, "x" * 2_001),
        ):
            with pytest.raises(HTTPException) as refused:
                await EXT_AuditRetention.legal_hold(env("ROOT_ID"), *arguments)
            assert refused.value.status_code == 422, arguments

    def test_only_a_registered_class_is_placed_under_a_hold(self, server, held):
        answer = server.post(
            HOLD,
            json={"registration_name": "no-such-class", "reason": "x"},
            headers={"X-API-Key": env("ROOT_API_KEY")},
        )
        assert answer.status_code == 404, answer.text

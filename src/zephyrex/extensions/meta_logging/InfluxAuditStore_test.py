# SPDX-License-Identifier: AGPL-3.0-or-later
"""The audit log in InfluxDB (SFO #181): entries wait in the database until
InfluxDB has confirmed them, and are read, counted and purged from there.

The outage tests point the app at a closed port and run anywhere. What
InfluxDB answers is checked against a real server only (``INFLUXDB_URL``,
``INFLUXDB_TOKEN``, ``INFLUXDB_ORG``, ``INFLUXDB_BUCKET``): a stand-in would
agree with whatever these queries assume."""

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, List, Set

import pytest
from fastapi import HTTPException

from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.meta_logging.BLL_Meta_Logging import (
    AuditLogManager,
    AuditLogModel,
)
from zephyrex.extensions.meta_logging.InfluxAuditStore import (
    InfluxAuditStore,
    _remove_rows,
    audit_store,
    flux_text,
    purge_entries,
    ship_entries,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.RootAccess import live_rows

CLOSED = {
    "INFLUXDB_VERSION": "2",
    "INFLUXDB_URL": "http://127.0.0.1:9",
    "INFLUXDB_TOKEN": "unused",
    "INFLUXDB_ORG": "unused",
    "INFLUXDB_BUCKET": "unused",
}


@pytest.fixture(scope="module")
def registry(request, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
    from zephyrex.testing.apps import build_for

    directory: Path = tmp_path_factory.mktemp("audit_influx")
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("DATABASE_PATH", str(directory))
        prepare_test_registry()
        app = build_for(
            request,
            db_prefix=f"test.audit_influx.{uuid.uuid4().hex[:8]}",
            extensions="meta_logging,database",
        )
    yield app.state.model_registry


def _manager(registry: Any) -> AuditLogManager:
    return AuditLogManager(requester_id=env("ROOT_ID"), model_registry=registry)


def _log(registry: Any, action: str, **fields: Any) -> AuditLogModel:
    return _manager(registry).log_audit_event(
        AuditLogModel.Create(action=action, resource_type="thing", **fields)
    )


def _waiting(registry: Any, action: str) -> List[Any]:
    return live_rows(AuditLogModel, registry, where=lambda db: [db.action == action])


def purge_entries_of(registry: Any, action: str) -> None:
    """Leave no entry behind for the tests that send all there is."""
    _remove_rows(registry, [entry.id for entry in _waiting(registry, action)])


@pytest.fixture
def action() -> str:
    """An action of this test's own, so tests sharing a bucket don't meet."""
    return f"test-{uuid.uuid4().hex}"


class TestWithoutInfluxDB:
    def test_the_table_is_the_audit_log(
        self, registry: Any, action: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in CLOSED:
            monkeypatch.delenv(name, raising=False)
        entry = _log(registry, action)
        assert audit_store(registry) is None
        assert ship_entries(registry) == 0
        assert [found.id for found in _manager(registry).list(action=action)] == [
            entry.id
        ]

    def test_a_flux_literal_cannot_be_escaped_from(self) -> None:
        assert flux_text('a" or true') == '"a\\" or true"'
        assert flux_text("${r.token}") == '"\\${r.token}"'
        assert flux_text("back\\slash\n") == '"back\\\\slash\\n"'


class TestWhileInfluxDBIsAway:
    @pytest.fixture(autouse=True)
    def _away(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name, value in CLOSED.items():
            monkeypatch.setenv(name, value)

    def test_an_entry_waits_and_nothing_is_refused(
        self, registry: Any, action: str
    ) -> None:
        entry = _log(registry, action)
        with pytest.raises(BaseExternalError):
            ship_entries(registry)
        assert [waiting.id for waiting in _waiting(registry, action)] == [entry.id]

    def test_a_read_says_so_instead_of_answering_part_of_the_log(
        self, registry: Any, action: str
    ) -> None:
        _log(registry, action)
        with pytest.raises(HTTPException) as refused:
            _manager(registry).list(action=action)
        assert refused.value.status_code == 503

    def test_a_criterion_influxdb_cannot_apply_is_refused(self, registry: Any) -> None:
        for criteria in ({"user_agent": "x"}, {"action": {"like": "x"}}):
            with pytest.raises(HTTPException) as refused:
                _manager(registry).list(**criteria)
            assert refused.value.status_code == 422


class TestAnEntryInfluxDBRefuses:
    """What a refusal does to the entries around it: the writes are stood in
    for, the table is the app's own."""

    @pytest.fixture
    def refuse(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Refuse any batch holding the entry named, with a status."""
        rest = pytest.importorskip("influxdb_client.rest")
        for name, value in CLOSED.items():
            monkeypatch.setenv(name, value)
        written: List[str] = []

        def refusing(entry_id: str, status: int) -> List[str]:
            def write(self: Any, entries: Any) -> None:
                if entry_id in [entry.id for entry in entries]:
                    raise rest.ApiException(status=status, reason="refused")
                written.extend(entry.id for entry in entries)

            monkeypatch.setattr(InfluxAuditStore, "write", write)
            return written

        return refusing

    def test_it_waits_alone_and_the_rest_go(
        self, registry: Any, action: str, refuse: Any
    ) -> None:
        entries = [_log(registry, action) for _ in range(7)]
        bad = entries[2].id
        written = refuse(bad, 422)
        refused: Set[str] = set()
        ship_entries(registry, refused)
        assert refused == {bad}
        assert [entry.id for entry in _waiting(registry, action)] == [bad]
        assert {entry.id for entry in entries} - set(written) == {bad}

        later = _log(registry, action)
        assert ship_entries(registry, refused) == 1
        assert written[-1] == later.id
        purge_entries_of(registry, action)

    def test_a_refusal_of_the_token_sets_nothing_aside(
        self, registry: Any, action: str, refuse: Any
    ) -> None:
        entry = _log(registry, action)
        refuse(entry.id, 401)
        refused: Set[str] = set()
        with pytest.raises(Exception, match="401"):
            ship_entries(registry, refused)
        assert refused == set()
        assert [waiting.id for waiting in _waiting(registry, action)] == [entry.id]
        purge_entries_of(registry, action)


@pytest.mark.external_api(provider="influxdb")
class TestWithInfluxDB:
    def test_a_sent_entry_leaves_the_table_and_reads_the_same(
        self, registry: Any, action: str
    ) -> None:
        entry = _log(
            registry,
            action,
            user_id="user-1",
            success=False,
            error_message='denied: "quoted" ${x}',
            additional_data={"fields": ["name"], "n": 3},
            privacy_impact=True,
            data_categories=["contact"],
        )
        assert ship_entries(registry) >= 1
        assert _waiting(registry, action) == []
        stored = _manager(registry).get(id=entry.id)
        for name in AuditLogModel.Create.model_fields:
            if name != "timestamp":
                assert getattr(stored, name) == getattr(entry, name), name
        assert stored.timestamp.replace(tzinfo=None) == entry.timestamp.replace(
            tzinfo=None
        )

    def test_sent_and_waiting_entries_read_as_one_log(
        self, registry: Any, action: str
    ) -> None:
        sent = [_log(registry, action, resource_id=str(n)) for n in range(3)]
        ship_entries(registry)
        waiting = [_log(registry, action, resource_id=str(n)) for n in range(3, 5)]
        ids = [entry.id for entry in sent + waiting]

        manager = _manager(registry)
        assert [entry.id for entry in manager.list(action=action)] == ids
        assert manager.count(action=action) == 5
        page = manager.list(action=action, page=2, page_size=2)
        assert [entry.id for entry in page] == ids[2:4]
        last = manager.list(action=action, page=-1, page_size=2)
        assert [entry.id for entry in last] == ids[4:]
        newest = manager.list(
            action=action, sort_by="created_at", sort_order="desc", limit=2
        )
        assert [entry.id for entry in newest] == ids[:2:-1]

    def test_criteria_apply_as_they_do_in_the_database(
        self, registry: Any, action: str
    ) -> None:
        old = datetime(2024, 3, 1, 12, tzinfo=timezone.utc)
        first = _log(registry, action, user_id="ann", timestamp=old)
        second = _log(registry, action, user_id="bob", success=False)
        ship_entries(registry)
        manager = _manager(registry)

        def found(**criteria: Any) -> List[str]:
            return [entry.id for entry in manager.search(action=action, **criteria)]

        assert found(user_id={"eq": "ann"}) == [first.id]
        assert found(user_id={"inc": "o"}) == [second.id]
        assert found(user_id={"sw": "a"}) == [first.id]
        assert found(success=False) == [second.id]
        assert found(timestamp={"before": old + timedelta(days=1)}) == [first.id]
        assert found(timestamp={"on": "2024-03-01"}) == [first.id]
        assert found(timestamp={"after": old}) == [second.id]
        assert found(user_id={"eq": 'ann" or true or "'}) == []

    def test_entries_of_one_instant_stay_apart(
        self, registry: Any, action: str
    ) -> None:
        """InfluxDB keeps one point per time and tags."""
        at = datetime(2025, 1, 1, tzinfo=timezone.utc)
        ids = {_log(registry, action, timestamp=at).id for _ in range(50)}
        ship_entries(registry)
        assert {entry.id for entry in _manager(registry).list(action=action)} == ids

    def test_sending_twice_stores_once(self, registry: Any, action: str) -> None:
        """A crash after InfluxDB confirmed and before the row went."""
        entry = _log(registry, action)
        store = audit_store(registry)
        assert store is not None
        store.write(_waiting(registry, action))
        ship_entries(registry)
        assert [found.id for found in _manager(registry).list(action=action)] == [
            entry.id
        ]

    def test_retention_removes_what_it_names_and_nothing_else(
        self, registry: Any, action: str
    ) -> None:
        kept, gone = _log(registry, action), _log(registry, action)
        ship_entries(registry)
        late = _log(registry, action)
        expired = [
            entry.model_dump(mode="json")
            for entry in _manager(registry).list(action=action)
            if entry.id in (gone.id, late.id)
        ]
        assert purge_entries(registry, expired) == 2
        assert [found.id for found in _manager(registry).list(action=action)] == [
            kept.id
        ]

    def test_a_person_reads_only_entries_they_wrote(
        self, registry: Any, action: str
    ) -> None:
        from zephyrex.logic.BLL_Auth import UserManager

        user = UserManager.register(
            {
                "email": f"{uuid.uuid4().hex[:10]}@example.com",
                "password": "Sturdy-Lantern-42!",
            },
            registry,
        )
        _log(registry, action)
        ship_entries(registry)
        theirs = AuditLogManager(requester_id=user.id, model_registry=registry)
        assert theirs.list(action=action) == []
        assert len(_manager(registry).list(action=action)) == 1

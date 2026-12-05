# SPDX-License-Identifier: AGPL-3.0-or-later
"""Retention and legal holds: a retained eraser is skipped at deletion and
runs when due, ``forever`` never runs, a legal hold stops erasure and purge
until released, ``PRIVACY_ERASURE=off`` erases no data, settings that do not
fit fail the boot, and ``retention_for`` can be replaced per user."""

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, FrozenSet, Iterator, List, cast

import pytest
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    MetaData,
    String,
    Table,
    create_engine,
    event,
    insert,
    select,
)
from sqlalchemy.orm import Session

from zephyrex import ExtensionLoadError
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.auth_session import BLL_Session  # noqa: F401  (signs out)
from zephyrex.extensions.privacy import BLL_Retention, Erasure, Purge, Retention
from zephyrex.extensions.privacy.EXT_Privacy import EXT_Privacy
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Auth.user import UserCredentialModel
from zephyrex.logic.RootAccess import db_for
from zephyrex.testing.factories import create_user, current_if_match


@pytest.fixture
def errors() -> Iterator[List[str]]:
    lines: List[str] = []
    sink = logger.add(lines.append, level="ERROR", format="{message}")
    yield lines
    logger.remove(sink)


@pytest.fixture
def resolver() -> Iterator[None]:
    yield
    Retention.set_retention_for(None)


# -- The settings -------------------------------------------------------------


class TestTheSettings:
    def test_days_and_forever_per_eraser(self) -> None:
        assert Retention.parse_retain(" payment=2555, agreements=forever,") == {
            "payment": timedelta(days=2555),
            "agreements": Retention.FOREVER,
        }

    def test_unset_retains_nothing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(Retention.RETAIN_SETTING, raising=False)
        monkeypatch.delenv(Retention.MODE_SETTING, raising=False)
        assert Retention.retention_for("payment", "u") is None
        assert Retention.erasure_mode() == Retention.IMMEDIATE

    @pytest.mark.parametrize(
        "value",
        ["payment", "=30", "payment=0", "payment=-1", "payment=7y", "a=1,a=2"],
    )
    def test_a_malformed_value_is_refused(self, value: str) -> None:
        with pytest.raises(ValueError, match=Retention.RETAIN_SETTING):
            Retention.parse_retain(value)


class TestTheBoot:
    """A setting that does not fit the registered erasers stops the app
    building: a typo never erases what a law says to keep."""

    @pytest.fixture(autouse=True)
    def kept_eraser(self) -> Iterator[None]:
        Erasure.register_eraser("retention_test", lambda user_id, registry: None)
        yield
        Erasure._ERASERS.pop("retention_test", None)

    @pytest.mark.parametrize(
        "setting, value, named",
        [
            (Retention.RETAIN_SETTING, "retention_tset=30", "retention_tset"),
            (Retention.RETAIN_SETTING, "retention_test=thirty", "thirty"),
            (Retention.RETAIN_SETTING, "retention_test=0", "retention_test"),
            (Retention.RETAIN_SETTING, "credentials=30", "signs the account out"),
            (Retention.RETAIN_SETTING, "auth_session=30", "signs the account out"),
            (Retention.MODE_SETTING, "later", "later"),
        ],
    )
    def test_a_setting_that_does_not_fit_fails_the_boot(
        self, monkeypatch: pytest.MonkeyPatch, setting: str, value: str, named: str
    ) -> None:
        monkeypatch.setenv(setting, value)
        with pytest.raises(ExtensionLoadError, match=named):
            EXT_Privacy.on_initialize()

    def test_settings_that_fit_boot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "retention_test=forever")
        monkeypatch.setenv(Retention.MODE_SETTING, "Immediate")
        assert EXT_Privacy.on_initialize() is True


class TestRetentionFor:
    def test_an_app_decides_per_user(self, resolver: None) -> None:
        """Users in one region keep payment records seven years, others none."""
        regions = {"eu-user": "eu", "us-user": "us"}
        Retention.set_retention_for(
            lambda eraser, user_id: (
                timedelta(days=2555)
                if eraser == "payment" and regions[user_id] == "us"
                else None
            )
        )
        assert Retention.retention_for("payment", "us-user") == timedelta(days=2555)
        assert Retention.retention_for("payment", "eu-user") is None
        assert Retention.retention_for("gifts", "us-user") is None
        Retention.set_retention_for(None)
        assert Retention.retention_for("payment", "us-user") is None

    @pytest.mark.parametrize("answer", [timedelta(days=-1), 30, "7y", object()])
    def test_an_answer_that_makes_no_sense_keeps_the_data(
        self, resolver: None, errors: List[str], answer: Any
    ) -> None:
        Retention.set_retention_for(lambda eraser, user_id: answer)
        assert Retention.retention_for("payment", "u") == Retention.FOREVER
        assert any("kept for good" in line for line in errors)

    def test_a_failing_answer_keeps_the_data(
        self, resolver: None, errors: List[str]
    ) -> None:
        def broken(eraser: str, user_id: str) -> Any:
            raise LookupError("no region")

        Retention.set_retention_for(broken)
        assert Retention.retention_for("payment", "u") == Retention.FOREVER
        assert any("LookupError" in line for line in errors)

    def test_zero_means_now(self, resolver: None) -> None:
        Retention.set_retention_for(lambda eraser, user_id: timedelta(0))
        assert Retention.retention_for("payment", "u") is None


# -- Purge under a legal hold ---------------------------------------------------

NOW = datetime(2026, 11, 2, 12, 0, 0)
LONG_AGO = NOW - timedelta(days=31)
CUTOFF = NOW - timedelta(days=30)

metadata = MetaData()
users = Table(
    "users",
    metadata,
    Column("id", String, primary_key=True),
    Column("deleted_at", DateTime),
)
conversations = Table(
    "conversations",
    metadata,
    Column("id", String, primary_key=True),
    Column("created_by_user_id", String, ForeignKey("users.id")),
    Column("deleted_at", DateTime),
)
messages = Table(
    "messages",
    metadata,
    Column("id", String, primary_key=True),
    Column("created_by_user_id", String, ForeignKey("users.id")),
    Column(
        "conversation_id", String, ForeignKey("conversations.id", ondelete="CASCADE")
    ),
    Column("deleted_at", DateTime),
)
reactions = Table(
    "reactions",
    metadata,
    Column("id", String, primary_key=True),
    Column("message_id", String, ForeignKey("messages.id")),
    Column("deleted_at", DateTime),
)
holds = Table(
    Purge.HOLDS_TABLE,
    metadata,
    Column("id", String, primary_key=True),
    Column("user_id", String),
    Column("released_at", DateTime),
    Column("deleted_at", DateTime),
)


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _foreign_keys(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    metadata.create_all(engine)
    with Session(engine) as opened:
        yield opened
    engine.dispose()


def _ids(session: Session, table: Table) -> set:
    return set(session.execute(select(table.c.id)).scalars())


def _seed(session: Session) -> None:
    """A held user's deleted conversation, with a deleted message in it from
    someone else and a deleted reaction to that; and an unheld user's."""
    for table, rows in (
        # One key set per insert: executemany binds every row by the first's keys.
        (
            users,
            [
                {"id": "held", "deleted_at": LONG_AGO},
                {"id": "other", "deleted_at": None},
            ],
        ),
        (
            conversations,
            [
                {"id": "c-held", "created_by_user_id": "held", "deleted_at": LONG_AGO},
                {
                    "id": "c-other",
                    "created_by_user_id": "other",
                    "deleted_at": LONG_AGO,
                },
            ],
        ),
        (
            messages,
            [
                {
                    "id": "m-held",
                    "created_by_user_id": "other",
                    "conversation_id": "c-held",
                    "deleted_at": LONG_AGO,
                },
                {
                    "id": "m-other",
                    "created_by_user_id": "other",
                    "conversation_id": "c-other",
                    "deleted_at": LONG_AGO,
                },
            ],
        ),
        (
            reactions,
            [
                {"id": "r-held", "message_id": "m-held", "deleted_at": LONG_AGO},
                {"id": "r-other", "message_id": "m-other", "deleted_at": LONG_AGO},
            ],
        ),
    ):
        session.execute(insert(table), cast(List[Dict[str, Any]], rows))
    session.commit()


class TestPurgeUnderAHold:
    def test_a_hold_keeps_its_user_and_everything_that_leads_to_them(
        self, session: Session
    ) -> None:
        _seed(session)
        keep = Purge.held_rows(metadata, session, frozenset({"held"}), "users")
        assert keep == {
            "users": {("held",)},
            "conversations": {("c-held",)},
            "messages": {("m-held",)},
            "reactions": {("r-held",)},
        }

        Purge.purge_deleted(metadata, session, CUTOFF, keep)

        assert _ids(session, users) == {"held", "other"}
        assert _ids(session, conversations) == {"c-held"}
        assert _ids(session, messages) == {"m-held"}
        assert _ids(session, reactions) == {"r-held"}

    def test_released_the_next_pass_purges_them(self, session: Session) -> None:
        _seed(session)
        held = Purge.held_rows(metadata, session, frozenset({"held"}), "users")
        Purge.purge_deleted(metadata, session, CUTOFF, held)

        released = Purge.held_rows(metadata, session, frozenset(), "users")
        assert released == {}
        Purge.purge_deleted(metadata, session, CUTOFF, released)

        assert _ids(session, users) == {"other"}
        assert _ids(session, conversations) == set()
        assert _ids(session, messages) == set()
        assert _ids(session, reactions) == set()

    def test_no_hold_purges_as_before(self, session: Session) -> None:
        _seed(session)
        assert Purge.purge_deleted(metadata, session, CUTOFF) == {
            "reactions": 2,
            "messages": 2,
            "conversations": 2,
            "users": 1,
        }

    def test_only_a_live_unreleased_hold_holds(self, session: Session) -> None:
        session.execute(
            insert(holds),
            [
                {"id": "h1", "user_id": "a", "released_at": None, "deleted_at": None},
                {"id": "h2", "user_id": "b", "released_at": NOW, "deleted_at": None},
                {"id": "h3", "user_id": "c", "released_at": None, "deleted_at": NOW},
            ],
        )
        session.commit()
        assert Purge.held_in(metadata, session) == frozenset({"a"})

    def test_the_purge_reads_the_holds_itself(self, session: Session) -> None:
        _seed(session)
        _hold(session, "held")
        Purge.purge_deleted(metadata, session, CUTOFF, accounts="users")
        assert _ids(session, users) == {"held", "other"}
        assert _ids(session, conversations) == {"c-held"}
        assert _ids(session, messages) == {"m-held"}
        assert _ids(session, reactions) == {"r-held"}


def _hold(session: Session, user_id: str) -> None:
    session.execute(
        insert(holds),
        [
            {
                "id": f"hold-{user_id}",
                "user_id": user_id,
                "released_at": None,
                "deleted_at": None,
            }
        ],
    )
    session.commit()


def _held_survive(session: Session) -> None:
    assert _ids(session, users) == {"held", "other"}
    assert _ids(session, conversations) == {"c-held"}
    assert _ids(session, messages) == {"m-held"}
    assert _ids(session, reactions) == {"r-held"}


class TestAHoldPlacedDuringAPurge:
    """A hold placed while a purge pass runs: the held rows survive, or the
    placement returns only once the pass has committed; never an accepted
    hold whose rows a running pass then deletes."""

    @pytest.fixture
    def engines(self, tmp_path: Any) -> Iterator[Any]:
        """Two connections to one SQLite file in WAL mode, as the app runs it:
        the purge's, and another transaction's (each usable from a thread)."""
        url = f"sqlite:///{tmp_path / 'purge.db'}"
        shared = {"check_same_thread": False}
        purging = create_engine(url, connect_args=shared)

        @event.listens_for(purging, "connect")
        def _foreign_keys(connection: Any, _record: Any) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

        other = create_engine(url, connect_args=shared)
        with purging.connect() as connection:
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        metadata.create_all(purging)
        with Session(purging) as session:
            _seed(session)
        yield purging, other
        purging.dispose()
        other.dispose()

    @staticmethod
    def _place(engine: Any, user_id: str, commit: bool = True) -> Session:
        """Place a hold as ``BLL_Retention.place_hold`` does: under the
        holds lock, in one transaction."""
        session = Session(engine)
        Purge.lock_holds(session)
        session.execute(
            insert(holds),
            [
                {
                    "id": f"hold-{user_id}",
                    "user_id": user_id,
                    "released_at": None,
                    "deleted_at": None,
                }
            ],
        )
        if commit:
            session.commit()
        return session

    def test_a_placement_waits_for_the_running_pass(
        self, engines: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second thread places a hold while the pass is mid-run. It cannot
        commit until the pass has: when it returns, the pass that deleted the
        rows had already committed, before the hold existed."""
        purging, other = engines
        order: List[str] = []
        started = threading.Event()
        done = threading.Event()
        failed: List[BaseException] = []

        def placement() -> None:
            started.set()
            try:
                self._place(other, "held").close()
                order.append("hold committed")
            except BaseException as exc:  # noqa: BLE001
                failed.append(exc)
            finally:
                done.set()

        original = Purge._purge_table
        threads: List[threading.Thread] = []

        def hold_placed_meanwhile(table: Table, *args: Any) -> int:
            if not threads:
                thread = threading.Thread(target=placement)
                threads.append(thread)
                thread.start()
                started.wait(5)
                # The pass holds the lock: the placement cannot get through.
                assert not done.wait(0.5), "a hold was placed inside a running pass"
            return original(table, *args)

        monkeypatch.setattr(Purge, "_purge_table", hold_placed_meanwhile)
        with Session(purging) as session:
            commit = session.commit

            def recorded_commit() -> None:
                commit()
                order.append("pass committed")

            monkeypatch.setattr(session, "commit", recorded_commit)
            Purge.purge_deleted(metadata, session, CUTOFF, accounts="users")
        threads[0].join(10)
        assert failed == []
        assert order.index("pass committed") < order.index("hold committed")

    def test_a_pass_waits_for_a_hold_being_placed(self, engines: Any) -> None:
        """A placement holds the lock, its hold not yet committed, when a pass
        starts: the pass waits, then sees the hold and keeps the rows."""
        purging, other = engines
        placing = self._place(other, "held", commit=False)
        done = threading.Event()
        failed: List[BaseException] = []

        def purge() -> None:
            try:
                with Session(purging) as session:
                    Purge.purge_deleted(metadata, session, CUTOFF, accounts="users")
            except BaseException as exc:  # noqa: BLE001
                failed.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=purge)
        thread.start()
        assert not done.wait(0.5), "a pass ran while a hold was being placed"
        placing.commit()
        placing.close()
        thread.join(10)
        assert failed == []
        with Session(purging) as session:
            _held_survive(session)

    def test_a_hold_seen_before_commit_undoes_the_pass(
        self, engines: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On a database without the lock, the read just before a pass
        commits is what catches a hold placed earlier in the pass: here it is
        made to see one, the pass's deletes are rolled back, and it runs again
        keeping the held user's rows."""
        purging, _other = engines
        reads: List[FrozenSet[str]] = []

        def holds_appear_after_the_first_read(*_args: Any) -> FrozenSet[str]:
            seen: FrozenSet[str] = frozenset() if not reads else frozenset({"held"})
            reads.append(seen)
            return seen

        monkeypatch.setattr(Purge, "held_in", holds_appear_after_the_first_read)
        warnings: List[str] = []
        sink = logger.add(warnings.append, level="WARNING", format="{message}")
        try:
            with Session(purging) as session:
                Purge.purge_deleted(metadata, session, CUTOFF, accounts="users")
                _held_survive(session)
        finally:
            logger.remove(sink)
        assert any("placed during a purge pass" in line for line in warnings)

    def test_without_a_hold_the_same_pass_purges_them(self, engines: Any) -> None:
        """The control: the same seed with no hold purges the held user's rows,
        so a hold is what keeps them above."""
        purging, _other = engines
        with Session(purging) as session:
            Purge.purge_deleted(metadata, session, CUTOFF, accounts="users")
            assert _ids(session, users) == {"other"}
            assert _ids(session, messages) == set()


class TestTheHoldsLock:
    def test_postgresql_takes_the_advisory_lock(self) -> None:
        """On PostgreSQL every placement and pass takes one transaction-scoped
        advisory lock, on the fixed privacy key."""
        executed: List[Any] = []
        connection = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
        session = SimpleNamespace(
            connection=lambda: connection,
            execute=lambda statement, params=None: executed.append(
                (str(statement), params)
            ),
        )
        Purge.lock_holds(session)  # type: ignore[arg-type]
        assert executed == [
            ("SELECT pg_advisory_xact_lock(:key)", {"key": Purge.HOLDS_LOCK_KEY})
        ]
        assert Purge.HOLDS_LOCK_KEY < 2**63


class TestTablesTheDatabaseLacks:
    """The metadata holds every model the process imported; an extension the
    app never loaded has no table. The purge skips those tables rather than
    failing on them (``no such table``, the cause of the one failure of
    test_purge_keeps_a_held_users_rows: a_p_i_keys)."""

    @pytest.fixture
    def partial(self) -> Iterator[Any]:
        wider = MetaData()
        for table in metadata.sorted_tables:
            table.to_metadata(wider)
        Table(
            "absent_things",
            wider,
            Column("id", String, primary_key=True),
            Column("user_id", String, ForeignKey("users.id")),
            Column("deleted_at", DateTime),
        )
        engine = create_engine("sqlite://")
        metadata.create_all(engine)
        with Session(engine) as opened:
            _seed(opened)
            yield wider, opened
        engine.dispose()

    def test_a_hold_is_kept_past_an_absent_table(self, partial: Any) -> None:
        wider, session = partial
        _hold(session, "held")
        Purge.purge_deleted(wider, session, CUTOFF, accounts="users")
        _held_survive(session)

    def test_a_purge_without_holds_runs_past_it(self, partial: Any) -> None:
        wider, session = partial
        Purge.purge_deleted(wider, session, CUTOFF, accounts="users")
        assert _ids(session, users) == {"other"}


# -- Deleting accounts ----------------------------------------------------------


class TestRetentionOnAccountDeletion(ExtensionServerMixin):
    extension_class = EXT_Privacy

    @pytest.fixture
    def erased(self) -> Iterator[List[str]]:
        """A data eraser, named for the loaded extension, recording whom it
        erased; removed afterwards."""
        calls: List[str] = []
        saved = Erasure._ERASERS.get("privacy")
        Erasure.register_eraser(
            "privacy", lambda user_id, registry: calls.append(user_id)
        )
        yield calls
        Erasure._ERASERS.pop("privacy", None)
        if saved is not None:
            Erasure._ERASERS["privacy"] = saved

    @staticmethod
    def _registry(server: Any) -> Any:
        return server.app.state.model_registry

    @staticmethod
    def _delete(server: Any, user: Any) -> Any:
        headers = {"Authorization": f"Bearer {user.jwt}"}
        headers.update(current_if_match(server, "/v1/user", headers))
        response = server.delete("/v1/user", headers=headers)
        assert response.status_code in (200, 204), response.text
        return response

    @staticmethod
    def _admin_delete(server: Any, user: Any) -> None:
        from zephyrex.logic.BLL_Auth import UserManager

        UserManager(
            model_registry=server.app.state.model_registry,
            requester_id=env("ROOT_ID"),
        ).delete(id=user.id)

    def _due(self, server: Any, now: datetime) -> Dict[str, List[str]]:
        return BLL_Retention.run_due_erasures(
            self._registry(server), Erasure.registered_erasers(), now
        )

    @staticmethod
    def _credentials(server: Any, user: Any) -> List[Any]:
        registry = server.app.state.model_registry
        db = UserCredentialModel.DB(registry.DB.manager.Base)
        return (
            db.list(
                requester_id=env("ROOT_ID"),
                model_registry=registry,
                filters=[db.user_id == user.id, db.deleted_at.is_(None)],
            )
            or []
        )

    def test_a_retained_eraser_is_skipped_then_runs_when_due(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=30")
        user = create_user(server)
        before = datetime.now(timezone.utc)
        self._delete(server, user)

        assert erased == []
        assert self._credentials(server, user) == []  # still signed out
        kept = BLL_Retention.retained_for(user.id, self._registry(server))
        assert set(kept) == {"privacy"}
        due = kept["privacy"]
        assert isinstance(due, datetime)
        assert before + timedelta(days=30) <= due <= before + timedelta(days=31)

        self._due(server, due - timedelta(minutes=1))
        assert user.id not in erased
        ran = self._due(server, due + timedelta(minutes=1))
        assert user.id in ran.get("privacy", [])
        assert erased.count(user.id) == 1
        assert BLL_Retention.retained_for(user.id, self._registry(server)) == {}
        # Done once: the next pass has nothing for them.
        self._due(server, due + timedelta(days=1))
        assert erased.count(user.id) == 1

    def test_forever_never_runs(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=forever")
        user = create_user(server)
        self._delete(server, user)
        assert BLL_Retention.retained_for(user.id, self._registry(server)) == {
            "privacy": Retention.FOREVER
        }
        self._due(server, datetime.now(timezone.utc) + timedelta(days=365 * 100))
        assert user.id not in erased

    def test_a_failed_due_erasure_stays_for_the_next_pass(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=1")
        user = create_user(server)
        self._delete(server, user)
        later = datetime.now(timezone.utc) + timedelta(days=2)

        def failing(user_id: str, registry: Any) -> None:
            raise RuntimeError("storage unavailable")

        Erasure.register_eraser("privacy", failing)
        assert user.id not in self._due(server, later).get("privacy", [])
        assert "privacy" in BLL_Retention.retained_for(user.id, self._registry(server))
        Erasure.register_eraser("privacy", lambda uid, registry: erased.append(uid))
        assert user.id in self._due(server, later).get("privacy", [])
        assert erased.count(user.id) == 1

    def test_the_report_says_what_was_kept(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=forever")
        user = create_user(server)
        report = Erasure.erase_user(user.id, self._registry(server))
        assert report.retained == {"privacy": Retention.FOREVER}
        assert report.to_dict()["retained"] == {"privacy": "forever"}
        assert "privacy" not in report.erased_extensions

    def test_off_erases_no_data_but_signs_the_account_out(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(Retention.MODE_SETTING, "off")
        user = create_user(server)
        self._delete(server, user)
        assert erased == []
        assert self._credentials(server, user) == []
        # Nothing is pending: the deployment erases nothing itself.
        assert BLL_Retention.retained_for(user.id, self._registry(server)) == {}
        self._due(server, datetime.now(timezone.utc) + timedelta(days=365 * 100))
        assert user.id not in erased

    def test_unset_erases_at_deletion_as_before(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(Retention.RETAIN_SETTING, raising=False)
        monkeypatch.delenv(Retention.MODE_SETTING, raising=False)
        user = create_user(server)
        self._delete(server, user)
        assert erased == [user.id]
        assert BLL_Retention.retained_for(user.id, self._registry(server)) == {}

    def test_retention_for_decides_per_user(
        self, server: Any, erased: List[str], resolver: None
    ) -> None:
        kept, erased_now = create_user(server), create_user(server)
        Retention.set_retention_for(
            lambda eraser, user_id: Retention.FOREVER if user_id == kept.id else None
        )
        self._delete(server, kept)
        self._delete(server, erased_now)
        assert erased == [erased_now.id]
        assert BLL_Retention.retained_for(kept.id, self._registry(server)) == {
            "privacy": Retention.FOREVER
        }

    # Legal holds.

    def _hold(self, server: Any, user: Any) -> None:
        BLL_Retention.place_hold(
            self._registry(server), user.id, "subpoena 2026-117", env("ROOT_ID")
        )

    def _release(self, server: Any, user: Any) -> None:
        BLL_Retention.release_hold(
            self._registry(server), user.id, "case closed", env("ROOT_ID")
        )

    def test_a_hold_blocks_erasure_until_released(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(Retention.RETAIN_SETTING, raising=False)
        user = create_user(server)
        self._hold(server, user)
        self._admin_delete(server, user)

        assert erased == []
        assert self._credentials(server, user) == []
        assert "privacy" in BLL_Retention.retained_for(user.id, self._registry(server))
        later = datetime.now(timezone.utc) + timedelta(days=1)
        assert user.id not in self._due(server, later).get("privacy", [])
        assert user.id not in erased

        self._release(server, user)
        assert user.id in self._due(server, later).get("privacy", [])
        assert erased.count(user.id) == 1

    def test_a_hold_keeps_retention_running_after_release(
        self, server: Any, erased: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Released before the data falls due, it still waits for the date."""
        monkeypatch.setenv(Retention.RETAIN_SETTING, "privacy=30")
        user = create_user(server)
        self._hold(server, user)
        self._admin_delete(server, user)
        self._release(server, user)
        soon = datetime.now(timezone.utc) + timedelta(days=1)
        assert user.id not in self._due(server, soon).get("privacy", [])
        assert user.id not in erased

    def test_purge_keeps_a_held_users_rows(
        self, server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real purge pass on the app's database reads the hold, through
        its own session, from the hold model's own table."""
        user = create_user(server)
        self._hold(server, user)
        reads: List[FrozenSet[str]] = []
        original = Purge.held_in

        def recorded(metadata: Any, session: Any, *rest: Any) -> FrozenSet[str]:
            held = original(metadata, session, *rest)
            reads.append(held)
            return held

        monkeypatch.setattr(Purge, "held_in", recorded)
        service = Purge.PurgeService(
            requester_id=env("ROOT_ID"),
            model_registry=self._registry(server),
            retention=timedelta(days=30),
        )
        held_table = db_for(BLL_Retention.PrivacyLegalHoldModel, self._registry(server))
        assert held_table.__tablename__ == Purge.HOLDS_TABLE
        service.purge()
        assert reads and all(user.id in held for held in reads)

        self._release(server, user)
        reads.clear()
        service.purge()
        assert reads and all(user.id not in held for held in reads)

    def test_one_hold_at_a_time_and_none_to_release(self, server: Any) -> None:
        from fastapi import HTTPException

        user = create_user(server)
        self._hold(server, user)
        with pytest.raises(HTTPException) as again:
            self._hold(server, user)
        assert again.value.status_code == 409
        self._release(server, user)
        with pytest.raises(HTTPException) as none:
            self._release(server, user)
        assert none.value.status_code == 404

    def test_a_release_that_cannot_be_audited_keeps_the_hold(
        self, server: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = create_user(server)
        self._hold(server, user)

        def unrecorded(*args: Any) -> None:
            raise RuntimeError("audit log unavailable")

        monkeypatch.setattr(BLL_Retention, "_audit", unrecorded)
        with pytest.raises(BLL_Retention.LegalHoldReleaseUnaudited):
            self._release(server, user)
        assert user.id in BLL_Retention.held_user_ids(self._registry(server))

    def test_placing_and_releasing_are_logged(self, server: Any) -> None:
        lines: List[str] = []
        sink = logger.add(lines.append, level="WARNING", format="{message}")
        try:
            user = create_user(server)
            self._hold(server, user)
            self._release(server, user)
        finally:
            logger.remove(sink)
        assert any(
            "legal_hold_placed" in line and user.id in line and "subpoena" in line
            for line in lines
        )
        assert any(
            "legal_hold_released" in line and "case closed" in line for line in lines
        )

    def test_only_root_holds(self, server: Any) -> None:
        user, target = create_user(server), create_user(server)
        headers = {"Authorization": f"Bearer {user.jwt}"}
        path = f"/v1/privacy/legal-hold/{target.id}"
        assert (
            server.post(path, json={"reason": "mine"}, headers=headers).status_code
            == 403
        )
        assert server.get(path, headers=headers).status_code == 403
        assert (
            server.post(
                f"{path}/release", json={"reason": "mine"}, headers=headers
            ).status_code
            == 403
        )
        assert target.id not in BLL_Retention.held_user_ids(self._registry(server))

    def test_root_places_reads_and_releases_through_the_routes(
        self, server: Any
    ) -> None:
        manager = BLL_Retention.LegalHoldManager(
            model_registry=self._registry(server), requester_id=env("ROOT_ID")
        )
        user = create_user(server)
        request = BLL_Retention.LegalHoldRequest
        placed = manager.place_route(user.id, request(reason="subpoena"))
        assert placed.held and placed.reason == "subpoena"
        assert manager.read_route(user.id).held
        released = manager.release_route(user.id, request(reason="closed"))
        assert not released.held and released.release_reason == "closed"
        read = manager.read_route(user.id)
        assert not read.held and read.release_reason == "closed"

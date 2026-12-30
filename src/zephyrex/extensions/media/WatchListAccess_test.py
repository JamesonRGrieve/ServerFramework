# SPDX-License-Identifier: AGPL-3.0-or-later
"""A watch-list's access follows the list (migration 002): members hold a
grant on it, its rows inherit from it, and the routes read as the
requester.

- A member added before the grants existed keeps the list once migration
  002 has run; one removed before it, and a stranger, find nothing (404).
- Migration 002 renames the reference columns, writes each live member's
  grant once, and its downgrade takes the grants and the names back, on a
  populated database.
- The REST shapes are what they were: ``list_id`` and ``title_id`` in the
  paths, the same keys in every answer, and no new name on the wire."""

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator, List

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection

from zephyrex.database import StaticPermissions
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.media.BLL_Media import (
    WATCH_LISTS_RESOURCE,
    WatchListMemberModel,
)
from zephyrex.extensions.media.BLL_Media_test import CATALOGUE, acquainted
from zephyrex.extensions.media.EXT_Media import EXT_Media
from zephyrex.lib.Environment import env
from zephyrex.lib.QueryBudget import collect_reports
from zephyrex.logic.RootAccess import create_as, root_delete
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    ProbeWork,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

EXTENSIONS = Path(__file__).resolve().parents[1]
MEDIA_001 = EXTENSIONS / "media" / "migrations" / "versions" / "001_watch_lists.py"
MEDIA_002 = (
    EXTENSIONS / "media" / "migrations" / "versions" / "002_watch_list_access.py"
)
ACL_001 = EXTENSIONS / "acl_rbac" / "migrations" / "versions" / "001_initial.py"


def _module(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"m_{uuid.uuid4().hex}", path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(connection: Connection, step: Any) -> Any:
    if connection.in_transaction():
        connection.commit()
    with connection.begin():
        with Operations.context(MigrationContext.configure(connection)):
            return step()


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestAccessFollowsTheList(ExtensionServerMixin):
    extension_class = EXT_Media

    @pytest.fixture(autouse=True)
    def catalogue(self, monkeypatch):
        async def info(media: str) -> Dict[str, Any]:
            return CATALOGUE[media]

        monkeypatch.setattr(EXT_Media, "get_media_info", info)

    def _start(self, server: Any, keeper: Any) -> str:
        made = server.post(
            "/v1/watch-lists", json={"name": "Films"}, headers=_headers(keeper)
        )
        assert made.status_code == 200, made.text
        return str(made.json()["id"])

    def test_a_member_from_before_the_grants_keeps_the_list(
        self, server, model_registry
    ):
        keeper, kept_on, removed, stranger = (create_user(server) for _ in range(4))
        list_id = self._start(server, keeper)
        # Memberships as the code before migration 002 wrote them: a row
        # each, and no grant.
        for member in (kept_on, removed):
            create_as(
                WatchListMemberModel,
                model_registry,
                keeper.id,
                watch_list_id=list_id,
                user_id=member.id,
            )
        root_delete(
            WatchListMemberModel,
            model_registry,
            where=lambda db: [db.watch_list_id == list_id, db.user_id == removed.id],
        )

        def pick(user: Any) -> int:
            return int(
                server.get(
                    f"/v1/watch-lists/{list_id}/pick", headers=_headers(user)
                ).status_code
            )

        assert pick(kept_on) == 404  # no grant yet

        migration = _module(MEDIA_002)
        with model_registry.DB.manager.engine.connect() as connection:
            assert _run(connection, migration._grant_members) == 1
            # A second run finds them all granted.
            assert _run(connection, migration._grant_members) == 0

        assert pick(kept_on) == 200
        assert pick(removed) == 404
        assert pick(stranger) == 404
        assert pick(keeper) == 200

    def test_a_member_reads_and_adds_but_does_not_share(self, server):
        keeper, alex, sam = (create_user(server) for _ in range(3))
        acquainted(server, keeper, alex, sam)
        list_id = self._start(server, keeper)
        shared = server.post(
            f"/v1/watch-lists/{list_id}/members",
            json={"user_id": alex.id},
            headers=_headers(keeper),
        )
        assert shared.status_code == 200, shared.text
        added = server.post(
            f"/v1/watch-lists/{list_id}/titles",
            json={"media_id": "tmdb:movie:603"},
            headers=_headers(alex),
        )
        assert added.status_code == 200, added.text
        title_id = added.json()["title_id"]
        watched = server.post(
            f"/v1/watch-lists/titles/{title_id}/watched",
            json={"watched": True},
            headers=_headers(alex),
        )
        assert watched.status_code == 200, watched.text
        assert watched.json()["watched_on"] is not None
        refused = server.post(
            f"/v1/watch-lists/{list_id}/members",
            json={"user_id": sam.id},
            headers=_headers(alex),
        )
        assert refused.status_code == 403
        unwanted = server.post(
            f"/v1/watch-lists/titles/{title_id}/want",
            json={"want": False},
            headers=_headers(alex),
        )
        assert unwanted.status_code == 200, unwanted.text
        assert unwanted.json()["wanted_by"] == []

    def test_one_who_leaves_reads_the_list_no_more(self, server):
        keeper, alex = create_user(server), create_user(server)
        acquainted(server, keeper, alex)
        list_id = self._start(server, keeper)
        server.post(
            f"/v1/watch-lists/{list_id}/members",
            json={"user_id": alex.id},
            headers=_headers(keeper),
        )
        left = server.post(
            f"/v1/watch-lists/{list_id}/members/{alex.id}/remove",
            json={},
            headers=_headers(alex),
        )
        assert left.status_code == 200, left.text
        assert alex.id not in left.json()["member_ids"]
        gone = server.get(f"/v1/watch-lists/{list_id}/pick", headers=_headers(alex))
        assert gone.status_code == 404
        mine = server.get("/v1/watch-lists/mine", headers=_headers(alex))
        assert mine.json()["lists"] == []

    def test_the_shapes_on_the_wire_are_unchanged(self, server):
        keeper, alex = create_user(server), create_user(server)
        acquainted(server, keeper, alex)
        list_id = self._start(server, keeper)
        entry = server.post(
            f"/v1/watch-lists/{list_id}/members",
            json={"user_id": alex.id},
            headers=_headers(keeper),
        ).json()
        title = server.post(
            f"/v1/watch-lists/{list_id}/titles",
            json={"media_id": "tmdb:movie:603"},
            headers=_headers(keeper),
        ).json()
        pick = server.get(
            f"/v1/watch-lists/{list_id}/pick", headers=_headers(alex)
        ).json()
        mine = server.get("/v1/watch-lists/mine", headers=_headers(alex)).json()

        # updated_at is the one addition: the version a change names (If-Match).
        assert set(entry) == {
            "id",
            "name",
            "keeper_id",
            "member_ids",
            "titles",
            "updated_at",
        }
        assert set(title) == {
            "title_id",
            "id",
            "title",
            "kind",
            "year",
            "overview",
            "url",
            "image",
            "added_by",
            "watched_on",
            "wanted_by",
            "updated_at",
        }
        assert set(pick) == {"title", "everyone", "wanted_by", "of"}
        assert set(mine) == {"lists"}
        for answer in (entry, title, pick, mine):
            assert "watch_list" not in str(answer)


# -- Migration 002 on a populated SQLite database ------------------------------


@pytest.fixture
def database() -> Iterator[Connection]:
    """Media as migration 001 left it, and acl_rbac's permissions."""
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        _run(connection, _module(ACL_001).upgrade)
        _run(connection, _module(MEDIA_001).upgrade)
        yield connection
    engine.dispose()


def _populate(connection: Connection) -> None:
    rows = [
        "INSERT INTO watch_lists (id, name, created_by_user_id) VALUES"
        " ('live', 'Films', 'keeper'), ('gone', 'Old', 'keeper')",
        "UPDATE watch_lists SET deleted_at = '2026-01-01' WHERE id = 'gone'",
        "INSERT INTO watch_list_members (id, list_id, user_id, deleted_at) VALUES"
        " ('m1', 'live', 'alex', NULL), ('m2', 'live', 'sam', NULL),"
        " ('m3', 'live', 'left', '2026-01-01'), ('m4', 'gone', 'alex', NULL)",
        "INSERT INTO watch_list_titles (id, list_id, media_id, title, kind) VALUES"
        " ('t1', 'live', 'tmdb:movie:603', 'The Matrix', 'movie')",
        "INSERT INTO watch_list_wants (id, title_id, created_by_user_id) VALUES"
        " ('w1', 't1', 'alex')",
        # Another extension's grant, which neither direction touches.
        "INSERT INTO permissions (id, resource_type, resource_id, user_id,"
        " can_view, can_execute, can_copy, can_edit, can_delete, can_share,"
        " enabled) VALUES ('other', 'conversations', 'c1', 'alex',"
        " 1, 0, 0, 1, 0, 0, 1)",
    ]
    _run(connection, lambda: [connection.execute(text(row)) for row in rows])


def _columns(connection: Connection, table: str) -> List[str]:
    return [column["name"] for column in inspect(connection).get_columns(table)]


def _grants(connection: Connection) -> List[tuple]:
    return sorted(
        tuple(row)
        for row in connection.execute(
            text(
                "SELECT resource_type, resource_id, user_id, can_view, can_edit,"
                " can_delete, created_by_user_id FROM permissions"
            )
        )
    )


def test_the_migration_grants_each_live_member_and_back(database: Connection):
    _populate(database)
    migration = _module(MEDIA_002)
    root = env("ROOT_ID")
    other = ("conversations", "c1", "alex", 1, 1, 0, None)

    _run(database, migration.upgrade)
    assert "watch_list_id" in _columns(database, "watch_list_members")
    assert "watch_list_id" in _columns(database, "watch_list_titles")
    assert "watch_list_title_id" in _columns(database, "watch_list_wants")
    assert "list_id" not in _columns(database, "watch_list_titles")
    assert _grants(database) == sorted(
        [
            other,
            (WATCH_LISTS_RESOURCE, "live", "alex", 1, 1, 0, root),
            (WATCH_LISTS_RESOURCE, "live", "sam", 1, 1, 0, root),
        ]
    )
    # The rows keep their references under the new names.
    assert database.execute(
        text("SELECT watch_list_title_id FROM watch_list_wants")
    ).scalar_one() == ("t1")

    _run(database, migration.downgrade)
    assert "list_id" in _columns(database, "watch_list_members")
    assert "title_id" in _columns(database, "watch_list_wants")
    assert "watch_list_id" not in _columns(database, "watch_list_titles")
    assert _grants(database) == [other]
    assert database.execute(
        text("SELECT list_id FROM watch_list_titles")
    ).scalar_one() == ("live")

    _run(database, migration.upgrade)
    assert len(_grants(database)) == 3


def test_an_empty_database_migrates_both_ways(database: Connection):
    migration = _module(MEDIA_002)
    _run(database, migration.upgrade)
    _run(database, migration.downgrade)
    _run(database, migration.upgrade)
    assert _grants(database) == []


# Query probes (zephyrex.testing.QueryProbes). A probe whose call adds rows
# to the list it reads starts a fresh list. The world's copies are the
# prober's own lists, so mine_route is asked by someone on none: it reads
# none of them. What it does for someone on many is tested below.
_PROBE_TITLE = "tmdb:movie:603"


def _probe_list(context: ProbeContext, *, member: bool = False) -> str:
    made = context.server.post(
        "/v1/watch-lists", json={"name": "Probe"}, headers=context.headers
    )
    assert made.status_code == 200, made.text
    list_id = str(made.json()["id"])
    if member:
        added = _probe_member(context, list_id)
        assert added.status_code == 200, added.text
    return list_id


def _probe_member(context: ProbeContext, list_id: str) -> Any:
    return context.server.post(
        f"/v1/watch-lists/{list_id}/members",
        json={"user_id": context.extra["mate"].id},
        headers=context.headers,
    )


def _probe_title(context: ProbeContext, list_id: str) -> Any:
    return context.server.post(
        f"/v1/watch-lists/{list_id}/titles",
        json={"media_id": _PROBE_TITLE},
        headers=context.headers,
    )


def _probe_shared(context: ProbeContext) -> Dict[str, str]:
    if "shared" not in context.extra:
        list_id = _probe_list(context, member=True)
        added = _probe_title(context, list_id)
        assert added.status_code == 200, added.text
        context.extra["shared"] = {
            "list_id": list_id,
            "title_id": str(added.json()["title_id"]),
        }
    shared: Dict[str, str] = context.extra["shared"]
    return shared


def _probe_search(context: ProbeContext) -> Any:
    return context.server.get(
        "/v1/watch-lists/search", params={"q": "matrix"}, headers=context.headers
    )


def _probe_mine(context: ProbeContext) -> Any:
    return context.server.get(
        "/v1/watch-lists/mine", headers=_headers(context.extra["bystander"])
    )


def _probe_start(context: ProbeContext) -> Any:
    return context.server.post(
        "/v1/watch-lists", json={"name": "Probe"}, headers=context.headers
    )


def _probe_add_member(context: ProbeContext) -> Any:
    return _probe_member(context, _probe_list(context))


def _probe_remove_member(context: ProbeContext) -> Any:
    list_id = _probe_list(context, member=True)
    return context.server.post(
        f"/v1/watch-lists/{list_id}/members/{context.extra['mate'].id}/remove",
        json={},
        headers=context.headers,
    )


def _probe_add_title(context: ProbeContext) -> Any:
    return _probe_title(context, _probe_list(context))


def _probe_want(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/watch-lists/titles/{_probe_shared(context)['title_id']}/want",
        json={"want": True},
        headers=context.headers,
    )


def _probe_watched(context: ProbeContext) -> Any:
    return context.server.post(
        f"/v1/watch-lists/titles/{_probe_shared(context)['title_id']}/watched",
        json={"watched": True},
        headers=context.headers,
    )


def _probe_remove_title(context: ProbeContext) -> Any:
    added = _probe_title(context, _probe_list(context))
    assert added.status_code == 200, added.text
    return context.server.post(
        f"/v1/watch-lists/titles/{added.json()['title_id']}/remove",
        json={},
        headers=context.headers,
    )


def _probe_pick(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/watch-lists/{_probe_shared(context)['list_id']}/pick",
        headers=context.headers,
    )


QUERY_PROBES = {
    "WatchListManager.search_route": _probe_search,
    "WatchListManager.mine_route": _probe_mine,
    "WatchListManager.start_route": _probe_start,
    "WatchListManager.add_member_route": _probe_add_member,
    "WatchListManager.remove_member_route": _probe_remove_member,
    "WatchListManager.add_title_route": _probe_add_title,
    "WatchListManager.want_route": _probe_want,
    "WatchListManager.watched_route": _probe_watched,
    "WatchListManager.remove_title_route": _probe_remove_title,
    "WatchListManager.pick_route": _probe_pick,
}


class TestWatchListQueryProbes(ExtensionServerMixin):
    extension_class = EXT_Media

    @pytest.fixture(autouse=True)
    def catalogue(self, monkeypatch):
        async def info(media: str) -> Dict[str, Any]:
            return CATALOGUE[media]

        async def search(
            query: str, kind: Any = None, limit: int = 10
        ) -> List[Dict[str, Any]]:
            return [CATALOGUE[_PROBE_TITLE]]

        monkeypatch.setattr(EXT_Media, "get_media_info", info)
        monkeypatch.setattr(EXT_Media, "search_media", search)

    def test_mine_asks_as_much_however_many_lists(
        self, server: Any, monkeypatch: Any
    ) -> None:
        """One read each of the members, titles and wants, not one a list;
        each list still shows its own."""
        # Kept for a second otherwise: on a busy machine that ran out between
        # the warming call and the measured one, a statement more.
        monkeypatch.setattr(StaticPermissions, "DENIALS_SEEN_TTL_SECONDS", 0.0)
        keeper, mate = create_user(server), create_user(server)
        acquainted(server, keeper, mate)
        context = ProbeContext(
            server=server,
            user=keeper,
            team=None,
            entity=None,
            headers=_headers(keeper),
            extra={"mate": mate},
        )

        def add() -> str:
            list_id = _probe_list(context, member=True)
            added = _probe_title(context, list_id)
            assert added.status_code == 200, added.text
            return list_id

        def mine() -> Any:
            server.get("/v1/watch-lists/mine", headers=context.headers)
            with collect_reports() as reports:
                found = server.get("/v1/watch-lists/mine", headers=context.headers)
            assert found.status_code == 200, found.text
            return found.json()["lists"], ProbeWork.of(reports)

        kept = {add()}
        lists, few = mine()
        assert {entry["id"] for entry in lists} == kept
        assert few.statements > 0
        kept |= {add() for _ in range(5)}
        lists, many = mine()
        assert {entry["id"] for entry in lists} == kept
        for entry in lists:
            assert entry["member_ids"] == [mate.id]
            assert [title["id"] for title in entry["titles"]] == [_PROBE_TITLE]
        assert many.statements == few.statements, (few.shapes, many.shapes)

    def test_query_probes_flat_with_unrelated_data(self, server: Any) -> None:
        """Starting, sharing, filling and picking from one list do the same
        work however many other lists, members and titles there are."""
        prober, mate = create_user(server), create_user(server)
        acquainted(server, prober, mate)
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "WatchListManager"
        ]
        assert {route.key for route in routes} >= set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=prober,
                team=None,
                entity=None,
                headers=_headers(prober),
                extra={"mate": mate, "bystander": create_user(server)},
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "media"),
        )

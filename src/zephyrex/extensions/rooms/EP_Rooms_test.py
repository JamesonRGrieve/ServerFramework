# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rooms against a real server and database. Teams are the rooms here: a
team's own changes and its memberships' go to the team's room. The tests
cover joining (only the record's viewers), live changes that carry no record
data, catch-up by cursor, resets, polling pages, deletes, revocation and dry
runs."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any, Optional

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.rooms import BLL_Rooms
from zephyrex.extensions.rooms.BLL_Rooms import RoomManager
from zephyrex.extensions.rooms.EXT_Rooms import EXT_Rooms
from zephyrex.lib.Environment import env
from zephyrex.lib.Rooms import room_of
from zephyrex.logic.BLL_Auth import TeamManager, UserModel, UserTeamManager
from zephyrex.logic.RootAccess import root_update
from zephyrex.testing.factories import create_team, create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.streams import revoke_token
from zephyrex.testing.WorldCopy import extension_tables

FRAME_TIMEOUT_SECONDS = 5.0
ROOM_HOOKS = ("rooms_created", "rooms_updated", "note_rooms", "_after_delete")


def _request(headers: Optional[list[tuple[bytes, bytes]]] = None) -> Request:
    """A request whose client stays connected (the test closes the stream)."""

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/stream",
            "query_string": b"",
            "headers": headers or [],
        },
        receive=receive,
    )


class Stream:
    """One open room stream, read frame by frame."""

    def __init__(self, body: AsyncIterator[str]) -> None:
        self._body = body

    async def frame(self) -> str:
        return await asyncio.wait_for(
            self._body.__anext__(), timeout=FRAME_TIMEOUT_SECONDS
        )

    async def event(self) -> tuple[str, dict[str, Any], Optional[str]]:
        """The next (event, data, id), skipping comments."""
        while True:
            frame = await self.frame()
            if frame.startswith(":"):
                continue
            fields = dict(
                line.split(": ", 1)
                for line in frame.strip().splitlines()
                if ": " in line
            )
            return fields["event"], json.loads(fields["data"]), fields.get("id")

    async def close(self) -> None:
        await self._body.aclose()  # type: ignore[attr-defined]


@pytest.fixture(scope="module", autouse=True)
def team_rooms() -> Iterator[None]:
    """Map teams to their own room and memberships to their team's, for this
    module only."""
    room_of(TeamManager, lambda team: ("team", team.id))
    # A membership belongs to two rooms, its team's and its member's (the
    # shape of a scene in its own room and its campaign's).
    room_of(
        UserTeamManager,
        lambda membership: [("team", membership.team_id), ("user", membership.user_id)],
    )
    yield
    for manager in (TeamManager, UserTeamManager):
        registry = manager._hook_registry
        for timings in registry.hooks.values():
            for timing in ("before", "after"):
                timings[timing][:] = [
                    h for h in timings[timing] if h["func"].__name__ not in ROOM_HOOKS
                ]
        registry._invalidate()


class TestRooms(ExtensionServerMixin):
    extension_class = EXT_Rooms

    @staticmethod
    def _rooms(model_registry: Any, user: Any) -> RoomManager:
        return RoomManager(requester_id=user.id, model_registry=model_registry)

    async def _join(
        self,
        model_registry: Any,
        user: Any,
        team_id: str,
        since: Optional[str] = None,
        last_event_id: Optional[str] = None,
        token: Optional[str] = None,
    ) -> Stream:
        headers = [(b"last-event-id", last_event_id.encode())] if last_event_id else []
        if token:
            headers.append((b"authorization", f"Bearer {token}".encode()))
        response = await self._rooms(model_registry, user).events_route(
            request=_request(headers), room_type="team", room_id=team_id, since=since
        )
        stream = Stream(response.body_iterator)
        assert await stream.frame() == ": connected\n\n"
        return stream

    @staticmethod
    def _rename(model_registry: Any, user: Any, team_id: str) -> None:
        TeamManager(requester_id=user.id, model_registry=model_registry).update(
            team_id, description=f"changed {uuid.uuid4().hex[:6]}"
        )

    def _cursor(self, model_registry: Any, user: Any, team_id: str) -> Optional[str]:
        page = self._rooms(model_registry, user).changes_route(
            room_type="team", room_id=team_id
        )
        cursor: Optional[str] = page.next
        return cursor

    async def test_only_the_rooms_viewers_may_join(
        self, model_registry, admin_a, admin_b, team_a
    ):
        with pytest.raises(HTTPException) as err:
            await self._rooms(model_registry, admin_b).events_route(
                request=_request(), room_type="team", room_id=team_a.id
            )
        assert err.value.status_code == 404
        with pytest.raises(HTTPException) as err:
            self._rooms(model_registry, admin_b).changes_route(
                room_type="team", room_id=team_a.id
            )
        assert err.value.status_code == 404
        with pytest.raises(HTTPException) as err:
            self._rooms(model_registry, admin_a).changes_route(
                room_type="no such", room_id=team_a.id
            )
        assert err.value.status_code == 422

    async def test_a_change_reaches_the_room_without_the_records_data(
        self, model_registry, admin_a, team_a
    ):
        stream = await self._join(model_registry, admin_a, team_a.id)
        self._rename(model_registry, admin_a, team_a.id)
        event, data, change_id = await stream.event()
        await stream.close()
        assert event == "change" and change_id == data["id"]
        assert data["room"] == {"type": "team", "id": team_a.id}
        assert data["record"] == {"type": "team", "id": team_a.id}
        assert data["op"] == "updated" and data["etag"]
        assert set(data) == {"id", "room", "record", "op", "etag", "changed_at"}

    async def test_a_reconnect_catches_up_from_its_cursor(
        self, model_registry, admin_a, team_a
    ):
        cursor = self._cursor(model_registry, admin_a, team_a.id)
        self._rename(model_registry, admin_a, team_a.id)
        self._rename(model_registry, admin_a, team_a.id)

        replayed = await self._join(
            model_registry, admin_a, team_a.id, last_event_id=cursor
        )
        first, second = await replayed.event(), await replayed.event()
        assert first[0] == second[0] == "change"
        assert first[1]["changed_at"] <= second[1]["changed_at"]
        # Then live, with no duplicate of what was replayed.
        self._rename(model_registry, admin_a, team_a.id)
        live = await replayed.event()
        await replayed.close()
        assert live[2] not in {first[2], second[2]}

    async def test_an_unknown_cursor_resets(self, model_registry, admin_a, team_a):
        stream = await self._join(
            model_registry, admin_a, team_a.id, since="not-a-change"
        )
        event, data, _ = await stream.event()
        await stream.close()
        assert event == "reset" and "reason" in data

        page = self._rooms(model_registry, admin_a).changes_route(
            room_type="team", room_id=team_a.id, after="not-a-change"
        )
        assert page.reset is True and page.changes == []

    async def test_polling_pages_through_changes(self, model_registry, admin_a, team_a):
        rooms = self._rooms(model_registry, admin_a)
        start = rooms.changes_route(room_type="team", room_id=team_a.id)
        assert start.changes == []
        for _ in range(3):
            self._rename(model_registry, admin_a, team_a.id)
        page = rooms.changes_route(
            room_type="team", room_id=team_a.id, after=start.next, limit=2
        )
        assert len(page.changes) == 2 and page.reset is False
        rest = rooms.changes_route(room_type="team", room_id=team_a.id, after=page.next)
        assert len(rest.changes) == 1
        assert rest.next == rest.changes[0].id
        quiet = rooms.changes_route(
            room_type="team", room_id=team_a.id, after=rest.next
        )
        assert quiet.changes == [] and quiet.next == rest.next

    async def test_membership_create_and_delete_reach_the_team(
        self, model_registry, admin_a, user_b, team_a
    ):
        stream = await self._join(model_registry, admin_a, team_a.id)
        memberships = UserTeamManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        made = memberships.create(
            user_id=user_b.id, team_id=team_a.id, role_id=env("USER_ROLE_ID")
        )
        created = await stream.event()
        memberships.delete(made.id)
        deleted = await stream.event()
        await stream.close()
        assert created[1]["record"] == {"type": "user_team", "id": made.id}
        assert created[1]["op"] == "created"
        assert deleted[1]["record"] == {"type": "user_team", "id": made.id}
        assert deleted[1]["op"] == "deleted" and deleted[1]["etag"] is None

    async def test_a_record_in_two_rooms_reaches_both(
        self, model_registry, admin_a, user_b, team_a
    ):
        team_room = await self._join(model_registry, admin_a, team_a.id)
        response = await self._rooms(model_registry, user_b).events_route(
            request=_request(), room_type="user", room_id=user_b.id
        )
        own_room = Stream(response.body_iterator)
        assert await own_room.frame() == ": connected\n\n"

        memberships = UserTeamManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        made = memberships.create(
            user_id=user_b.id, team_id=team_a.id, role_id=env("USER_ROLE_ID")
        )
        in_team, in_own = await team_room.event(), await own_room.event()
        await team_room.close()
        await own_room.close()
        memberships.delete(made.id)
        assert in_team[1]["room"] == {"type": "team", "id": team_a.id}
        assert in_own[1]["room"] == {"type": "user", "id": user_b.id}
        assert in_team[1]["record"] == in_own[1]["record"]
        assert in_team[1]["id"] != in_own[1]["id"]

    async def test_a_member_who_loses_access_is_revoked(
        self, model_registry, admin_a, user_b, team_a, monkeypatch
    ):
        monkeypatch.setattr(BLL_Rooms, "ACCESS_RECHECK_SECONDS", 0.0)
        memberships = UserTeamManager(
            requester_id=admin_a.id, model_registry=model_registry
        )
        made = memberships.create(
            user_id=user_b.id, team_id=team_a.id, role_id=env("USER_ROLE_ID")
        )
        stream = await self._join(model_registry, user_b, team_a.id)
        memberships.delete(made.id)
        event, data, _ = await stream.event()
        await stream.close()
        assert event == "revoked"
        assert data == {"room": {"type": "team", "id": team_a.id}}

    @pytest.mark.parametrize("ended_by", ["account disabled", "session revoked"])
    async def test_a_signed_out_joiners_stream_ends(
        self, server, model_registry, monkeypatch, ended_by
    ):
        """It ends without ``revoked``: the client may sign in and rejoin."""
        owner = create_user(server)
        team = create_team(server, owner.id, name=f"Room {uuid.uuid4().hex[:8]}")
        monkeypatch.setattr(BLL_Rooms, "ACCESS_RECHECK_SECONDS", 0.0)
        stream = await self._join(model_registry, owner, team.id, token=owner.jwt)
        self._rename(model_registry, owner, team.id)
        assert (await stream.event())[0] != "revoked"
        if ended_by == "session revoked":
            revoke_token(monkeypatch, owner.jwt)
        else:
            root_update(UserModel, model_registry, owner.id, active=False)
        self._rename(model_registry, owner, team.id)
        with pytest.raises(StopAsyncIteration):
            await stream.event()

    async def test_a_dry_run_publishes_nothing(self, model_registry, admin_a, team_a):
        cursor = self._cursor(model_registry, admin_a, team_a.id)
        with model_registry.database_manager.rollback_scope() as scope:
            self._rename(model_registry, admin_a, team_a.id)
        assert any(hook.endswith("rooms_updated") for hook in scope.skipped_hooks)
        assert self._cursor(model_registry, admin_a, team_a.id) == cursor

    @staticmethod
    def _events(model_registry: Any, team_id: str) -> list:
        from zephyrex.extensions.rooms.BLL_Rooms import RoomEventModel

        DB = RoomEventModel.DB(model_registry.DB.manager.Base)
        session = model_registry.DB.session()
        try:
            rows: list = (
                session.query(DB.id, DB.created_at)
                .filter(DB.room_type == "team", DB.room_id == team_id)
                .all()
            )
            return rows
        finally:
            session.close()

    @staticmethod
    def _age(model_registry: Any, event_id: str, by: Any) -> None:
        """Move a change back in time, past what the room keeps."""
        from zephyrex.extensions.rooms.BLL_Rooms import RoomEventModel

        DB = RoomEventModel.DB(model_registry.DB.manager.Base)
        session = model_registry.DB.session()
        try:
            row = session.query(DB).filter(DB.id == event_id).one()
            row.created_at = row.created_at - by
            session.commit()
        finally:
            session.close()

    def test_writes_prune_a_room_at_most_once_a_while(
        self, model_registry, admin_a, team_a, monkeypatch
    ) -> None:
        """A burst of writes to a room deletes its expired changes once, not
        once per write."""
        import re

        from sqlalchemy import event
        from sqlalchemy.engine import Engine

        from zephyrex.extensions.rooms.BLL_Rooms import RoomEventModel

        monkeypatch.setattr(BLL_Rooms, "_LAST_PRUNE", {})
        table = RoomEventModel.DB(model_registry.DB.manager.Base).__tablename__
        pattern = re.compile(rf"^delete\s+from\s+\"?{table}\"?\b")
        deletes = [0]

        def before(conn, cursor, statement, parameters, context, many):
            if pattern.search(statement.lower().strip()):
                deletes[0] += 1

        event.listen(Engine, "before_cursor_execute", before)
        try:
            for _ in range(6):
                self._rename(model_registry, admin_a, team_a.id)
        finally:
            event.remove(Engine, "before_cursor_execute", before)
        assert deletes[0] == 1, deletes[0]

    def test_expired_changes_still_go_once_the_interval_passes(
        self, model_registry, admin_a, team_a, monkeypatch
    ) -> None:
        from datetime import timedelta

        monkeypatch.setattr(BLL_Rooms, "_LAST_PRUNE", {})
        self._rename(model_registry, admin_a, team_a.id)  # prunes, starts the clock
        old = max(self._events(model_registry, team_a.id), key=lambda e: e.created_at)
        self._age(model_registry, old.id, BLL_Rooms.RETENTION + timedelta(minutes=1))
        # Within the interval the expired change is left for the next prune...
        self._rename(model_registry, admin_a, team_a.id)
        assert old.id in {e.id for e in self._events(model_registry, team_a.id)}
        # ...and once it has passed, the next write removes it.
        room = ("team", team_a.id)
        BLL_Rooms._LAST_PRUNE[room] = BLL_Rooms._LAST_PRUNE[room] - (
            BLL_Rooms.PRUNE_EVERY + timedelta(seconds=1)
        )
        self._rename(model_registry, admin_a, team_a.id)
        left = {e.id for e in self._events(model_registry, team_a.id)}
        assert old.id not in left and len(left) >= 2

    def test_the_prune_clock_forgets_rooms_it_need_not_hold(self) -> None:
        """The per-room clock stays bounded: stale rooms are dropped once it
        passes its size."""
        from datetime import datetime, timedelta

        now = datetime(2026, 12, 8, 12, 0)
        clock = {
            ("team", str(i)): now - BLL_Rooms.PRUNE_EVERY - timedelta(seconds=1)
            for i in range(BLL_Rooms.PRUNE_CLOCK_SIZE)
        }
        clock[("team", "fresh")] = now
        BLL_Rooms._forget_stale(clock, now)
        assert clock == {("team", "fresh"): now}

    async def test_a_change_logged_by_system_is_not_everyones(
        self, model_registry, admin_a, team_a, admin_b
    ) -> None:
        """S3: the log is written as SYSTEM, and SYSTEM's rows are shared only
        on models that opt in (shared_when_system); room events do not, so
        someone outside the room reads none of them, directly or by route."""
        from zephyrex.extensions.rooms.BLL_Rooms import RoomEventModel

        DB = RoomEventModel.DB(model_registry.DB.manager.Base)
        assert getattr(DB, "shared_when_system", False) is not True
        self._rename(model_registry, admin_a, team_a.id)
        mine = DB.list(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            room_type="team",
            room_id=team_a.id,
        )
        assert mine, "the rename was logged"
        assert all(str(row["created_by_user_id"]) == env("SYSTEM_ID") for row in mine)
        theirs = DB.list(
            requester_id=admin_b.id,
            model_registry=model_registry,
            room_type="team",
            room_id=team_a.id,
        )
        assert theirs == []
        with pytest.raises(HTTPException) as refused:
            self._rooms(model_registry, admin_b).changes_route(
                room_type="team", room_id=team_a.id
            )
        assert refused.value.status_code == 404

    def test_the_room_events_schema_matches_its_model(self, server: Any) -> None:
        """The migrations build exactly the table the model declares, indexes
        included, so ``zephyrex migrate verify rooms`` finds nothing."""
        import io

        from zephyrex.cli import main

        out = io.StringIO()
        code = main(
            ["migrate", "verify", "rooms"],
            app=server.app,
            stdin=io.StringIO(),
            stdout=out,
            stderr=io.StringIO(),
        )
        result = json.loads(out.getvalue())["result"]
        assert code == 0, result
        assert result["blocking"] == [] and result["advisory"] == [], result

    def test_the_sweep_clears_rooms_no_one_writes_to(
        self, model_registry, admin_a, admin_b, team_a, team_b, monkeypatch
    ) -> None:
        """RPG, 2026-12-23: a write prunes only its own room, so a room gone
        quiet kept its changes for good. The sweep removes every room's
        expired changes, a batch at a time, and keeps the rest."""
        from datetime import timedelta

        monkeypatch.setattr(BLL_Rooms, "_LAST_PRUNE", {})
        self._rename(model_registry, admin_a, team_a.id)
        self._rename(model_registry, admin_a, team_a.id)
        self._rename(model_registry, admin_b, team_b.id)
        past = BLL_Rooms.RETENTION + timedelta(minutes=1)
        aged = set()
        for team in (team_a, team_b):
            for event in self._events(model_registry, team.id):
                self._age(model_registry, event.id, past)
                aged.add(event.id)
        # A fresh change in team_b's room; within the prune clock's interval,
        # so its write leaves the room's expired changes to the sweep.
        self._rename(model_registry, admin_b, team_b.id)
        fresh = {e.id for e in self._events(model_registry, team_b.id)} - aged
        assert len(fresh) == 1 and len(aged) >= 3

        removed = BLL_Rooms.sweep_expired(model_registry, batch=1)

        assert removed >= len(aged)
        assert self._events(model_registry, team_a.id) == []
        assert {e.id for e in self._events(model_registry, team_b.id)} == fresh

    def test_polling_reads_a_page_however_long_the_history(
        self, server: Any, model_registry: Any
    ) -> None:
        """The copies are more changes in the same room: asking where to
        start reads one of them, and a page no more than its limit.
        events_route, a stream that never ends, stays pending."""
        user = create_user(server)
        team = create_team(server, user.id, name=f"History {user.id[:8]}")
        self._rename(model_registry, user, team.id)
        first = self._cursor(model_registry, user, team.id)
        assert first is not None
        for _ in range(3):
            self._rename(model_registry, user, team.id)

        def probe(context: ProbeContext) -> Any:
            url = f"/v1/room/team/{team.id}/changes"
            start = context.server.get(url, headers=context.headers)
            assert start.status_code == 200 and start.json()["next"], start.text
            page = context.server.get(
                url, params={"after": first, "limit": 1}, headers=context.headers
            )
            assert len(page.json()["changes"]) == 1, page.text
            return page

        key = "RoomManager.changes_route"
        routes = [r for r in iter_custom_routes(server.app) if r.key == key]
        assert len(routes) == 1
        database = model_registry.database_manager
        assert_probes_flat(
            routes,
            {key: probe},
            ProbeContext(
                server=server,
                user=user,
                team=team,
                entity=None,
                headers={"Authorization": f"Bearer {user.jwt}"},
            ),
            database.engine,
            extension_tables(database.Base.metadata, "rooms"),
        )

    def test_the_sweep_runs_once_per_server(self, model_registry) -> None:
        services = EXT_Rooms.register_services(model_registry, env("SYSTEM_ID"))
        assert [type(s) for s in services] == [BLL_Rooms.RoomSweepService]
        assert services[0].once_per_server
        assert services[0].interval_seconds == BLL_Rooms.SWEEP_EVERY.total_seconds()

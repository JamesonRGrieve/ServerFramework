# SPDX-License-Identifier: AGPL-3.0-or-later
"""Gatherings against a real server: who sees one and who changes it, places
in the order guests said yes, proposals of another time, what each person is
told, and the calendar events that follow."""

import threading
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ExternalErrors import TransientExternalError
from zephyrex.extensions.gatherings.BLL_Gatherings import (
    MAX_INVITATIONS_EACH,
    MAX_NOTICES_EACH,
    MAX_PENDING_PROPOSALS,
    AnswerRequest,
    GatheringBookingModel,
    GatheringInvitationModel,
    GatheringManager,
    erase_gatherings,
    export_gatherings,
    places,
)
from zephyrex.extensions.gatherings.EXT_Gatherings import EXT_Gatherings
from zephyrex.lib.Environment import env
from zephyrex.lib.InboundSecurity import reset_rate_limit_counts
from zephyrex.logic.BackgroundWork import drain
from zephyrex.logic.RootAccess import create_as, root_delete, root_id
from zephyrex.testing.factories import (
    add_user_to_team,
    create_team,
    create_user,
    if_match_of,
)
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

URL = "/v1/gatherings"
STALE = {"If-Match": '"2000-01-01T00:00:00"'}
FRIDAY = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)


def _times(start: datetime = FRIDAY, hours: int = 3) -> Dict[str, str]:
    return {
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=hours)).isoformat(),
    }


def _headers(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _circle(server: Any, count: int) -> List[Any]:
    """A host and guests they can see: one team."""
    host, *others = (create_user(server) for _ in range(count))
    team = create_team(server, host.id, name=f"Circle {uuid.uuid4().hex[:8]}")
    for user in others:
        add_user_to_team(server, user.id, team.id, env("USER_ROLE_ID"))
    return [host, *others]


def _host(server: Any, host: Any, *guests: Any, **fields: Any) -> Dict[str, Any]:
    reset_rate_limit_counts()  # a probe hosts for the same guest many times over
    made = server.post(
        URL,
        json={
            "title": "Dinner",
            "user_ids": [g.id for g in guests],
            **_times(),
            **fields,
        },
        headers=_headers(host),
    )
    assert made.status_code == 200, made.text
    return dict(made.json())


def _read(server: Any, user: Any, gathering: Dict[str, Any]) -> Any:
    return server.get(f"{URL}/{gathering['id']}", headers=_headers(user))


def _act(
    server: Any,
    user: Any,
    gathering: Dict[str, Any],
    action: str,
    body: Optional[Dict[str, Any]] = None,
    held: Optional[Dict[str, str]] = None,
) -> Any:
    return server.post(
        f"{URL}/{gathering['id']}/{action}",
        json=body or {},
        headers={**_headers(user), **(held or if_match_of(gathering))},
    )


def _say(server: Any, user: Any, gathering: Dict[str, Any], answer: str) -> Any:
    said = _act(server, user, gathering, "answer", {"answer": answer})
    assert said.status_code == 200, said.text
    return said.json()


def test_places_go_in_order_and_one_given_up_goes_to_the_next() -> None:
    def guest(name: str, minute: Optional[int]) -> Any:
        since = None if minute is None else datetime(2026, 1, 1, 0, minute)
        return SimpleNamespace(id=name, user_id=name, place_since=since)

    line = [guest("c", 3), guest("a", 1), guest("none", None), guest("b", 2)]
    assert places(line, 1) == {"a": 0, "b": 1, "c": 2}
    assert places(line, None) == {"a": 0, "b": 0, "c": 0}
    assert places([g for g in line if g.id != "a"], 1) == {"b": 0, "c": 1}


class TestGatherings(ExtensionServerMixin):
    extension_class = EXT_Gatherings
    with_optional_extensions = ("auth_notifications", "calendar")

    def _told(self, server: Any, user: Any) -> List[str]:
        from zephyrex.extensions.auth_notifications.BLL_Auth_Notifications import (
            NotificationModel,
        )
        from zephyrex.logic.RootAccess import live_rows

        rows = live_rows(
            NotificationModel,
            server.app.state.model_registry,
            where=lambda db: [db.user_id == user.id],
        )
        return sorted(str(row.title) for row in rows)

    # -- who sees and changes it ------------------------------------------

    def test_only_its_host_and_guests_see_it(self, server: Any) -> None:
        host, guest, other = _circle(server, 3)
        made = _host(server, host, guest)
        assert made["host_id"] == host.id and made["you"] is None
        assert [g["user_id"] for g in made["guests"]] == [guest.id]
        assert _read(server, guest, made).json()["you"]["answer"] == "invited"
        assert _read(server, other, made).status_code == 404
        for action, body in (
            ("answer", {"answer": "yes"}),
            ("proposals", _times()),
            ("details", {"title": "Mine"}),
            ("cancel", {}),
            ("book", {}),
        ):
            assert _act(server, other, made, action, body).status_code == 404, action
        for user, there in ((host, True), (guest, True), (other, False)):
            mine = server.get(f"{URL}/mine", headers=_headers(user)).json()
            assert (made["id"] in {g["id"] for g in mine["gatherings"]}) is there

    def test_a_guest_changes_nothing_of_the_hosts(self, server: Any) -> None:
        host, guest, other = _circle(server, 3)
        made = _host(server, host, guest)
        for action, body in (
            ("details", {"title": "Mine"}),
            ("cancel", {}),
            ("invite", {"user_ids": [other.id]}),
            ("uninvite", {"user_id": guest.id}),
            ("proposals/none/answer", {"accept": True}),
            ("book", {"include_guests": True}),
        ):
            assert _act(server, guest, made, action, body).status_code == 403, action
        assert _read(server, host, made).json() == made

    def test_a_host_invites_only_accounts_they_can_see(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        stranger = create_user(server)
        refused = server.post(
            URL,
            json={"title": "Dinner", "user_ids": [stranger.id], **_times()},
            headers=_headers(host),
        )
        assert refused.status_code == 404
        made = _host(server, host, guest)
        assert (
            _act(server, host, made, "invite", {"user_ids": [stranger.id]}).status_code
            == 404
        )
        mine = server.get(f"{URL}/mine", headers=_headers(host)).json()["gatherings"]
        assert [g["counts"]["invited"] for g in mine] == [1]

    def test_guests_see_each_other_only_where_the_host_lets_them(
        self, server: Any
    ) -> None:
        host, one, two = _circle(server, 3)
        made = _host(server, host, one, two)
        _act(server, two, made, "answer", {"answer": "maybe", "note": "Work"})
        seen = _read(server, one, made).json()
        assert seen["guests"] == [] and two.id not in str(seen)
        assert seen["counts"]["maybe"] == 1
        notes = {
            g["user_id"]: g["note"] for g in _read(server, host, made).json()["guests"]
        }
        assert notes == {one.id: None, two.id: "Work"}

        opened = _act(server, host, made, "details", {"guests_see_each_other": True})
        assert opened.status_code == 200, opened.text
        shown = {g["user_id"]: g for g in _read(server, one, made).json()["guests"]}
        assert shown[two.id]["answer"] == "maybe" and shown[two.id]["note"] is None
        assert "Work" not in _read(server, one, made).text

    @pytest.mark.parametrize(
        "level, seen, said",
        [("deny_view", 404, 404), ("deny_edit", 200, 403)],
    )
    def test_a_denied_guest_is_kept_out(
        self, server: Any, level: str, seen: int, said: int
    ) -> None:
        host, guest, other = _circle(server, 3)
        made = _host(server, host, guest, other)
        denied = server.post(
            "/v1/access-denial",
            json={
                "resource_type": "gatherings",
                "resource_id": made["id"],
                "user_id": guest.id,
                level: True,
            },
            headers=_headers(host),
        )
        assert denied.status_code in (200, 201), denied.text
        assert _read(server, guest, made).status_code == seen
        listed = server.get(f"{URL}/mine", headers=_headers(guest)).json()
        assert bool(listed["gatherings"]) is (seen == 200)
        for action, body in (
            ("answer", {"answer": "yes"}),
            ("proposals", _times()),
            ("book", {}),
        ):
            assert _act(server, guest, made, action, body).status_code == said, action
        assert _read(server, other, made).status_code == 200
        assert _read(server, host, made).json()["counts"]["unanswered"] == 2

    # -- answers and places -----------------------------------------------

    def test_a_place_given_up_goes_to_the_next_in_line(self, server: Any) -> None:
        host, first, second, third = _circle(server, 4)
        made = _host(server, host, first, second, third, capacity=1)
        assert _say(server, first, made, "yes")["you"]["has_place"] is True
        assert _say(server, second, made, "yes")["you"]["waitlist_position"] == 1
        waiting = _say(server, third, made, "yes")
        assert waiting["you"]["waitlist_position"] == 2
        assert (waiting["counts"]["going"], waiting["counts"]["waiting"]) == (1, 2)
        # Saying yes again keeps their turn.
        assert _say(server, second, made, "yes")["you"]["waitlist_position"] == 1

        _say(server, first, made, "no")
        assert _read(server, second, made).json()["you"]["has_place"] is True
        assert _read(server, third, made).json()["you"]["waitlist_position"] == 1
        opened = "A place opened: Dinner"
        assert opened in self._told(server, second)
        assert opened not in self._told(server, third)

        _act(server, host, made, "details", {"capacity": None})
        assert _read(server, third, made).json()["you"]["has_place"] is True
        assert opened in self._told(server, third)

    def test_less_room_puts_the_last_in_line_back(self, server: Any) -> None:
        host, first, second = _circle(server, 3)
        made = _host(server, host, first, second)
        _say(server, first, made, "yes")
        _say(server, second, made, "yes")
        assert _act(server, host, made, "details", {"capacity": 1}).status_code == 200
        assert _read(server, first, made).json()["you"]["has_place"] is True
        assert _read(server, second, made).json()["you"]["waitlist_position"] == 1
        assert "You are on the waitlist: Dinner" in self._told(server, second)

    def test_two_at_once_do_not_both_take_the_last_place(self, server: Any) -> None:
        host, one, two = _circle(server, 3)
        made = _host(server, host, one, two, capacity=1)
        registry = server.app.state.model_registry
        start = threading.Barrier(2)
        failed: List[BaseException] = []

        def answer(user: Any) -> None:
            manager = GatheringManager(requester_id=user.id, model_registry=registry)
            start.wait()
            try:
                manager._answer(made["id"], AnswerRequest(answer="yes"))
            except HTTPException as refused:
                failed.append(refused)

        threads = [threading.Thread(target=answer, args=(u,)) for u in (one, two)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert failed == []
        counts = _read(server, host, made).json()["counts"]
        assert (counts["going"], counts["waiting"]) == (1, 1)

    def test_an_answer_names_the_gathering_as_read(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        moved = _act(server, host, made, "details", _times(FRIDAY + timedelta(days=1)))
        assert moved.json()["updated_at"] != made["updated_at"]
        # A yes to the time they read is not one to the time it is now.
        late = _act(server, guest, made, "answer", {"answer": "yes"})
        assert late.status_code == 412, late.text
        blind = server.post(
            f"{URL}/{made['id']}/answer",
            json={"answer": "yes"},
            headers=_headers(guest),
        )
        assert blind.status_code == 428, blind.text
        assert _read(server, guest, made).json()["you"]["answer"] == "invited"
        for action, body in (("details", {"title": "Old"}), ("cancel", {})):
            assert _act(server, host, made, action, body, held=STALE).status_code == 412
        # An answer makes no new version: the next guest's still holds.
        _say(server, guest, moved.json(), "yes")
        assert (
            _read(server, host, made).json()["updated_at"] == moved.json()["updated_at"]
        )

    # -- another time -----------------------------------------------------

    def test_an_accepted_time_moves_it_and_asks_everyone_again(
        self, server: Any
    ) -> None:
        host, one, two = _circle(server, 3)
        made = _host(server, host, one, two, capacity=1)
        _say(server, one, made, "yes")
        _say(server, two, made, "yes")
        saturday = _times(FRIDAY + timedelta(days=1))
        asked = _act(server, two, made, "proposals", {**saturday, "note": "Better"})
        assert asked.status_code == 200, asked.text
        (proposal,) = asked.json()["proposals"]
        assert "Another time proposed: Dinner" in self._told(server, host)
        # The other guest doesn't see it; the host does.
        assert _read(server, one, made).json()["proposals"] == []
        path = f"proposals/{proposal['id']}/answer"
        moved = _act(server, host, made, path, {"accept": True})
        assert moved.status_code == 200, moved.text
        now = moved.json()
        assert datetime.fromisoformat(now["starts_at"]) == FRIDAY + timedelta(days=1)
        assert now["counts"]["unanswered"] == 2 and now["counts"]["going"] == 0
        assert now["proposals"][0]["status"] == "accepted"
        for guest in (one, two):
            assert "New time: Dinner" in self._told(server, guest)
        # Their order in line holds while they are asked again.
        assert _say(server, two, now, "yes")["you"]["waitlist_position"] == 1
        assert _say(server, one, now, "yes")["you"]["has_place"] is True
        assert _act(server, host, now, path, {"accept": False}).status_code == 409

    def test_a_declined_time_changes_nothing(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        _say(server, guest, made, "yes")
        asked = _act(server, guest, made, "proposals", _times(FRIDAY, 5)).json()
        path = f"proposals/{asked['proposals'][0]['id']}/answer"
        kept = _act(server, host, made, path, {"accept": False}).json()
        assert kept["ends_at"] == made["ends_at"] and kept["counts"]["going"] == 1
        assert "The time stays: Dinner" in self._told(server, guest)

    def test_a_guest_has_few_proposals_waiting(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        codes = [
            _act(server, guest, made, "proposals", _times(FRIDAY, n + 1)).status_code
            for n in range(MAX_PENDING_PROPOSALS + 1)
        ]
        assert codes == [200] * MAX_PENDING_PROPOSALS + [409]

    # -- the end of it ----------------------------------------------------

    def test_called_off_it_is_still_seen_and_takes_no_answers(
        self, server: Any
    ) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        off = _act(server, host, made, "cancel").json()
        assert off["cancelled_at"] is not None
        assert "Called off: Dinner" in self._told(server, guest)
        assert _read(server, guest, made).json()["cancelled_at"] is not None
        assert _act(server, guest, off, "answer", {"answer": "yes"}).status_code == 409
        # Again, it tells nobody: it is for calendars that refused.
        told = self._told(server, guest)
        assert _act(server, host, off, "cancel").status_code == 200
        assert self._told(server, guest) == told

    def test_a_guest_taken_off_the_list_is_gone(self, server: Any) -> None:
        host, one, two = _circle(server, 3)
        made = _host(server, host, one, two, capacity=1)
        _say(server, one, made, "yes")
        _say(server, two, made, "yes")
        left = _act(server, host, made, "uninvite", {"user_id": one.id})
        assert left.status_code == 200, left.text
        assert [g["user_id"] for g in left.json()["guests"]] == [two.id]
        assert _read(server, one, made).status_code == 404
        assert _read(server, two, made).json()["you"]["has_place"] is True
        # Invited again, they start afresh.
        _act(server, host, made, "invite", {"user_ids": [one.id, two.id]})
        assert _read(server, one, made).json()["you"]["answer"] == "invited"
        assert _read(server, two, made).json()["you"]["answer"] == "yes"

    @pytest.mark.parametrize(
        "fields",
        [
            {"title": "  "},
            {"starts_at": "2030-01-01T10:00:00"},
            _times(datetime(2020, 1, 1, tzinfo=UTC)),
            _times(FRIDAY, 0),
            _times(FRIDAY, 24 * 40),
            {"capacity": 0},
        ],
        ids=["no title", "no zone", "past", "no length", "too long", "no room"],
    )
    def test_what_makes_no_sense_is_refused(
        self, server: Any, fields: Dict[str, Any]
    ) -> None:
        made = server.post(
            URL,
            json={"title": "Dinner", **_times(), **fields},
            headers=_headers(create_user(server)),
        )
        assert made.status_code == 422, made.text

    # -- being told -------------------------------------------------------

    def test_a_host_tells_someone_only_so_often(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)  # tells them once
        it = made
        for more in range(1, MAX_NOTICES_EACH):
            moved = _act(server, host, it, "details", _times(hours=3 + more))
            assert moved.status_code == 200, moved.text
            it = moved.json()
        refused = _act(server, host, it, "details", _times(hours=1))
        assert refused.status_code == 429, refused.text
        assert int(refused.headers["Retry-After"]) > 0
        kept = _read(server, host, made).json()
        assert kept["ends_at"] == it["ends_at"]
        assert len(self._told(server, guest)) == MAX_NOTICES_EACH
        # Another gathering is no way round it, and leaves nothing behind.
        again = server.post(
            URL,
            json={"title": "Lunch", "user_ids": [guest.id], **_times()},
            headers=_headers(host),
        )
        assert again.status_code == 429, again.text
        mine = server.get(f"{URL}/mine", headers=_headers(host)).json()
        assert [g["title"] for g in mine["gatherings"]] == ["Dinner"]
        # What tells nobody goes on, and calling it off always does.
        renamed = _act(server, host, it, "details", {"title": "Supper"})
        assert renamed.status_code == 200, renamed.text
        off = _act(server, host, renamed.json(), "cancel")
        assert off.status_code == 200, off.text
        assert "Called off: Supper" in self._told(server, guest)

    def test_someone_is_invited_only_so_often(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        codes = []
        for _ in range(MAX_INVITATIONS_EACH):
            _act(server, host, made, "uninvite", {"user_id": guest.id})
            invited = _act(server, host, made, "invite", {"user_ids": [guest.id]})
            codes.append(invited.status_code)
        assert codes == [200] * (MAX_INVITATIONS_EACH - 1) + [409]

    def test_the_database_holds_one_live_row_a_person(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        registry = server.app.state.model_registry
        with pytest.raises((HTTPException, IntegrityError)):
            create_as(
                GatheringInvitationModel,
                registry,
                root_id(),
                gathering_id=made["id"],
                user_id=guest.id,
            )

    # -- calendars --------------------------------------------------------

    @pytest.fixture
    def calendars(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        """Every connected calendar's events, by account label, and labels
        whose service is down."""
        from zephyrex.extensions.calendar import BLL_Calendar

        state = SimpleNamespace(events={}, down=set(), meanwhile=None)

        async def answer(
            account: Any, model_registry: Any, method: str, *args: Any
        ) -> Any:
            if account.label in state.down:
                raise TransientExternalError("down", provider=account.provider)
            theirs = state.events.setdefault(account.label, {})
            if method == "create_event":
                if state.meanwhile is not None:
                    await run_in_threadpool(state.meanwhile)
                event_id = uuid.uuid4().hex
                theirs[event_id] = args[0]
                return {"id": event_id}
            if method == "update_event":
                theirs[args[0]].update(args[1])
            elif method == "delete_event":
                del theirs[args[0]]
            return [] if method == "busy" else {}

        monkeypatch.setattr(BLL_Calendar, "on_account", answer)
        return state

    def _connect(self, server: Any, user: Any) -> None:
        made = server.post(
            "/v1/calendars/accounts",
            json={
                "provider": "caldav",
                "label": user.id,
                "calendar_url": "https://dav.example.org/cal/",
                "username": "someone",
                "password": "app-password",
            },
            headers=_headers(user),
        )
        assert made.status_code == 200, made.text

    def _let_book(self, server: Any, user: Any, host: Any) -> None:
        made = server.post(
            "/v1/calendars/shares",
            json={"viewer_user_id": host.id, "can_book": True},
            headers=_headers(user),
        )
        assert made.status_code == 200, made.text

    def test_the_host_books_only_coming_guests_who_let_them(
        self, server: Any, calendars: Any
    ) -> None:
        host, lets, shy, undecided = _circle(server, 4)
        for user in (host, lets, shy, undecided):
            self._connect(server, user)
        self._let_book(server, lets, host)
        self._let_book(server, undecided, host)
        made = _host(server, host, lets, shy, undecided)
        _say(server, lets, made, "yes")
        _say(server, shy, made, "yes")
        done = _act(server, host, made, "book", {"include_guests": True})
        assert done.status_code == 200, done.text
        assert set(done.json()["booked"]) == {host.id, lets.id}
        assert done.json()["not_booked"] == [shy.id]
        assert not calendars.events.get(shy.id)
        assert not calendars.events.get(undecided.id)
        # Asked again, nobody gets a second event; a guest adds their own.
        _act(server, host, made, "book", {"include_guests": True})
        assert len(calendars.events[lets.id]) == 1
        own = _act(server, shy, made, "book")
        assert own.json()["booked"] == [shy.id]
        assert _read(server, shy, made).json()["in_your_calendar"] is True

    def test_the_events_follow_the_gathering(self, server: Any, calendars: Any) -> None:
        host, guest = _circle(server, 2)
        for user in (host, guest):
            self._connect(server, user)
        made = _host(server, host, guest, place="Home")
        for user in (host, guest):
            assert _act(server, user, made, "book").json()["booked"] == [user.id]
        later = FRIDAY + timedelta(days=2)
        moved = _act(
            server, host, made, "details", {**_times(later), "place": None}
        ).json()
        assert moved["calendars_failed"] == 0
        for user in (host, guest):
            (event,) = calendars.events[user.id].values()
            assert event["start"] == later and event["location"] == ""
        _say(server, guest, moved, "no")
        assert calendars.events[guest.id] == {}

        calendars.down.add(host.id)
        off = _act(server, host, moved, "cancel")
        assert off.status_code == 200 and off.json()["calendars_failed"] == 1
        assert off.json()["cancelled_at"] is not None
        # Asked again once the calendar is back, nothing stays there.
        calendars.down.clear()
        again = _act(server, host, off.json(), "cancel")
        assert again.status_code == 200 and again.json()["calendars_failed"] == 0
        assert calendars.events[host.id] == {}

    def test_called_off_while_a_calendar_is_asked_no_event_stays(
        self, server: Any, calendars: Any
    ) -> None:
        (host,) = _circle(server, 1)
        self._connect(server, host)
        made = _host(server, host)
        manager = GatheringManager(
            requester_id=host.id, model_registry=server.app.state.model_registry
        )
        calendars.meanwhile = lambda: manager._cancel(made["id"])
        done = _act(server, host, made, "book")
        assert done.status_code == 200, done.text
        assert (done.json()["booked"], done.json()["not_booked"]) == ([], [host.id])
        assert calendars.events[host.id] == {}

    def test_an_event_whose_booking_was_given_up_goes_again(
        self, server: Any, calendars: Any
    ) -> None:
        (host,) = _circle(server, 1)
        self._connect(server, host)
        made = _host(server, host)
        calendars.meanwhile = lambda: root_delete(
            GatheringBookingModel,
            server.app.state.model_registry,
            where=lambda db: [db.gathering_id == made["id"]],
        )
        assert _act(server, host, made, "book").json()["failed"] == [host.id]
        assert calendars.events[host.id] == {}

    def test_an_erased_hosts_events_leave_their_guests_calendars(
        self, server: Any, calendars: Any
    ) -> None:
        host, guest = _circle(server, 2)
        self._connect(server, guest)
        made = _host(server, host, guest)
        assert _act(server, guest, made, "book").json()["booked"] == [guest.id]
        registry = server.app.state.model_registry
        erase_gatherings(host.id, registry)
        drain(registry.database_manager, timeout=20, close=False)
        assert calendars.events[guest.id] == {}

    def test_a_guest_who_stops_letting_them_is_not_touched(
        self, server: Any, calendars: Any
    ) -> None:
        host, guest = _circle(server, 2)
        self._connect(server, guest)
        self._let_book(server, guest, host)
        made = _host(server, host, guest)
        _say(server, guest, made, "yes")
        _act(server, host, made, "book", {"include_guests": True})
        stopped = server.post(
            f"/v1/calendars/shares/{host.id}/remove", json={}, headers=_headers(guest)
        )
        assert stopped.status_code == 200, stopped.text
        _act(server, host, made, "details", {"title": "Supper"})
        (event,) = calendars.events[guest.id].values()
        assert event["title"] == "Dinner"

    def test_a_calendar_that_refuses_can_be_asked_again(
        self, server: Any, calendars: Any
    ) -> None:
        (host,) = _circle(server, 1)
        self._connect(server, host)
        made = _host(server, host)
        calendars.down.add(host.id)
        assert _act(server, host, made, "book").json()["failed"] == [host.id]
        assert _read(server, host, made).json()["in_your_calendar"] is False
        calendars.down.clear()
        assert _act(server, host, made, "book").json()["booked"] == [host.id]

    # -- a user's data ----------------------------------------------------

    def test_an_erased_account_leaves_nothing_behind(self, server: Any) -> None:
        host, guest, other = _circle(server, 3)
        registry = server.app.state.model_registry
        hosted, joined = _host(server, host, guest), _host(server, other, guest)
        _act(server, guest, joined, "answer", {"answer": "yes", "note": "Mine"})
        found = export_gatherings(guest.id, registry)
        assert found["gatherings"] == [] and len(found["invitations"]) == 2
        assert len(export_gatherings(host.id, registry)["gatherings"]) == 1
        assert export_gatherings(host.id, registry)["invitations"] == []

        for _ in range(2):
            erase_gatherings(host.id, registry)
        assert _read(server, guest, hosted).status_code == 404
        erase_gatherings(guest.id, registry)
        assert _read(server, other, joined).json()["guests"] == []

    # -- work -------------------------------------------------------------

    def test_query_probes_flat_with_unrelated_data(
        self, server: Any, calendars: Any
    ) -> None:
        """Reading and changing one gathering is the same work however many
        others there are."""
        prober, mate, idle = _circle(server, 3)
        self._connect(server, prober)
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.manager.__name__ == "GatheringManager"
        ]
        assert {route.key for route in routes} == set(QUERY_PROBES)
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
                extra={"mate": mate, "idle": idle, "it": _host(server, prober, mate)},
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "gatherings"),
        )


def _probe(action: str, body: Dict[str, Any], as_mate: bool = False) -> Any:
    """``action`` on a gathering made for it."""

    def run(context: ProbeContext) -> Any:
        mate = context.extra["mate"]
        made = _host(context.server, context.user, mate)
        user = mate if as_mate else context.user
        return _act(context.server, user, made, action, body)

    return run


def _probe_read(context: ProbeContext) -> Any:
    return _read(context.server, context.user, context.extra["it"])


def _probe_mine(context: ProbeContext) -> Any:
    """As someone in none: the copies are the prober's own, so theirs grow."""
    idle = _headers(context.extra["idle"])
    return context.server.get(f"{URL}/mine", headers=idle)


def _probe_host(context: ProbeContext) -> Any:
    reset_rate_limit_counts()
    return context.server.post(
        URL,
        json={"title": "Probe", "user_ids": [context.extra["mate"].id], **_times()},
        headers=context.headers,
    )


def _probe_uninvite(context: ProbeContext) -> Any:
    return _probe("uninvite", {"user_id": context.extra["mate"].id})(context)


def _probe_invite(context: ProbeContext) -> Any:
    made = _host(context.server, context.user)
    body = {"user_ids": [context.extra["mate"].id]}
    return _act(context.server, context.user, made, "invite", body)


def _probe_decide(context: ProbeContext) -> Any:
    mate = context.extra["mate"]
    made = _host(context.server, context.user, mate)
    asked = _act(context.server, mate, made, "proposals", _times(FRIDAY, 6)).json()
    path = f"proposals/{asked['proposals'][0]['id']}/answer"
    return _act(context.server, context.user, made, path, {"accept": True})


QUERY_PROBES = {
    "GatheringManager.mine_route": _probe_mine,
    "GatheringManager.read_route": _probe_read,
    "GatheringManager.host_route": _probe_host,
    "GatheringManager.change_route": _probe("details", _times(FRIDAY, 5)),
    "GatheringManager.cancel_route": _probe("cancel", {}),
    "GatheringManager.invite_route": _probe_invite,
    "GatheringManager.uninvite_route": _probe_uninvite,
    "GatheringManager.answer_route": _probe("answer", {"answer": "yes"}, as_mate=True),
    "GatheringManager.propose_route": _probe("proposals", _times(), as_mate=True),
    "GatheringManager.decide_route": _probe_decide,
    "GatheringManager.book_route": _probe("book", {}),
}


class TestGatheringsAlone(ExtensionServerMixin):
    """Without the calendar and notification extensions it still works, less
    the calendars and the telling."""

    extension_class = EXT_Gatherings

    @pytest.fixture(scope="class")
    def server(self, request: Any) -> Any:
        from fastapi.testclient import TestClient

        from zephyrex.extensions.AbstractEXTTest import (
            server_db_prefix,
            server_extensions,
        )
        from zephyrex.pydantic2.sqlalchemy import prepare_test_registry
        from zephyrex.testing.apps import build_for

        prepare_test_registry()
        yield TestClient(
            build_for(
                request,
                db_prefix=server_db_prefix("gatherings_alone"),
                extensions=",".join(server_extensions(EXT_Gatherings)),
            )
        )

    def test_it_works_without_them(self, server: Any) -> None:
        host, guest = _circle(server, 2)
        made = _host(server, host, guest)
        assert _say(server, guest, made, "yes")["you"]["has_place"] is True
        assert _act(server, host, made, "book").status_code == 409
        off = _act(server, host, made, "cancel")
        assert off.status_code == 200 and off.json()["calendars_failed"] == 0

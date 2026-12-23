# SPDX-License-Identifier: AGPL-3.0-or-later
"""Birthday and anniversary reminders: when they fall, what they say, and
that each goes once, to the right account, through auth_notifications."""

import json
import os
from datetime import date

import pytest
from fastapi.testclient import TestClient

from zephyrex.extensions.genealogy.Reminders import (
    Occasion,
    due,
    message,
    next_occurrence,
    occasion,
    send_reminders,
)
from zephyrex.testing.factories import create_user

TODAY = date(2026, 6, 7)


def test_the_next_occurrence_is_this_year_or_next():
    assert next_occurrence(date(1990, 6, 14), TODAY) == date(2026, 6, 14)
    assert next_occurrence(date(1990, 6, 7), TODAY) == TODAY
    assert next_occurrence(date(1990, 1, 2), TODAY) == date(2027, 1, 2)


def test_a_leap_day_falls_on_the_28th_in_other_years():
    assert next_occurrence(date(1992, 2, 29), date(2026, 1, 1)) == date(2026, 2, 28)
    assert next_occurrence(date(1992, 2, 29), date(2028, 1, 1)) == date(2028, 2, 29)


def test_reminders_go_a_week_ahead_and_on_the_day():
    week = occasion("birthday", "p1", "Alex", date(1990, 6, 14), TODAY)
    day = occasion("birthday", "p2", "Sam", date(1991, 6, 7), TODAY)
    later = occasion("birthday", "p3", "Jo", date(1992, 6, 20), TODAY)
    assert [found.person_id for found in due([week, day, later])] == ["p1", "p2"]
    assert week.years == 36


def test_what_a_reminder_says():
    assert message(Occasion("birthday", "p", "Alex", date(2026, 6, 14), 7, 36)) == (
        "Alex’s birthday is in a week",
        "On Sunday 14 June. They turn 36.",
    )
    assert message(Occasion("anniversary", "p", "Sam", date(2026, 6, 7), 0, 1)) == (
        "Your anniversary with Sam is today",
        "On Sunday 7 June. 1 year together.",
    )


@pytest.fixture(scope="module")
def server(request):
    from conftest import CORE_COMPANION_EXTENSIONS

    from zephyrex.testing.apps import build_for
    from zephyrex.pydantic2.sqlalchemy import prepare_test_registry

    prepare_test_registry()
    worker = os.environ.get("PYTEST_XDIST_WORKER", "")
    names = ["genealogy", "auth_notifications", *CORE_COMPANION_EXTENSIONS]
    app = build_for(
        request,
        db_prefix=f"test.genealogy_reminders.{worker}",
        extensions=",".join(names),
    )
    yield TestClient(app)


def _headers(user):
    return {"Authorization": f"Bearer {user.jwt}"}


def test_reminders_reach_the_tree_owner_once(server):
    owner = create_user(server)
    me = server.post(
        "/v1/person",
        json={"person": {"name": "Me", "linked_user_id": owner.id}},
        headers=_headers(owner),
    ).json()["person"]["id"]
    alex = server.post(
        "/v1/person",
        json={"person": {"name": "Alex", "birth_date": "1990-06-14"}},
        headers=_headers(owner),
    ).json()["person"]["id"]
    tie = server.post(
        "/v1/relationship",
        json={
            "relationship": {
                "person_id": me,
                "target_person_id": alex,
                "kind": "partnership",
                "valid_from": "2020-06-07T00:00:00",
            }
        },
        headers=_headers(owner),
    )
    assert tie.status_code == 201, tie.text

    registry = server.app.state.model_registry
    assert send_reminders(registry, TODAY) >= 2
    assert send_reminders(registry, TODAY) == 0

    inbox = server.get("/v1/notifications", headers=_headers(owner)).json()[
        "notifications"
    ]
    titles = sorted(note["title"] for note in inbox)
    assert "Alex’s birthday is in a week" in titles
    assert "Your anniversary with Alex is today" in titles
    deliveries = server.get("/v1/user-notifications", headers=_headers(owner)).json()[
        "user_notifications"
    ]
    assert len(deliveries) == len(inbox)


def _people(server, owner, count, birth_date):
    for index in range(count):
        made = server.post(
            "/v1/person",
            json={"person": {"name": f"Kin {index}", "birth_date": birth_date}},
            headers=_headers(owner),
        )
        assert made.status_code == 201, made.text


def _notification_reads(registry):
    """A recorder of the SELECTs on the notification table."""
    from sqlalchemy import event

    from zephyrex.extensions.auth_notifications.BLL_Auth_Notifications import (
        NotificationModel,
    )

    table = NotificationModel.DB(registry.DB.manager.Base).__tablename__
    engine = registry.DB.manager.engine
    seen = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and table in statement:
            seen.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return seen, lambda: event.remove(engine, "before_cursor_execute", record)


def test_what_was_sent_is_read_once_however_many_reminders(server):
    """Telling the reminders already sent from the new ones is one read for
    the run, not one per reminder."""
    registry = server.app.state.model_registry
    send_reminders(registry, TODAY)  # whatever earlier tests left due
    owner = create_user(server)
    _people(server, owner, 5, "1990-06-14")
    assert send_reminders(registry, TODAY) == 5
    seen, stop = _notification_reads(registry)
    try:
        assert send_reminders(registry, TODAY) == 0
    finally:
        stop()
    assert len(seen) == 1


def test_a_second_owner_gets_their_own_reminders(server):
    """Two accounts with the same person's birthday each hear of it once:
    what one was sent does not count for the other."""
    registry = server.app.state.model_registry
    send_reminders(registry, TODAY)
    first, second = create_user(server), create_user(server)
    _people(server, first, 1, "1985-06-14")
    assert send_reminders(registry, TODAY) == 1
    _people(server, second, 1, "1985-06-14")
    assert send_reminders(registry, TODAY) == 1
    assert send_reminders(registry, TODAY) == 0


def test_a_birthday_without_a_year_is_reminded_without_an_age(server):
    """A birthday given as --MM-DD comes round every year, with no age."""
    registry = server.app.state.model_registry
    send_reminders(registry, TODAY)  # whatever earlier tests left due
    owner = create_user(server)
    made = server.post(
        "/v1/person",
        json={"person": {"name": "Robin", "birth_date": "--06-14"}},
        headers=_headers(owner),
    )
    assert made.status_code == 201, made.text
    assert send_reminders(registry, TODAY) == 1
    inbox = server.get("/v1/notifications", headers=_headers(owner)).json()[
        "notifications"
    ]
    (note,) = [n for n in inbox if "Robin" in n["title"]]
    assert note["title"] == "Robin’s birthday is in a week"
    assert "turn" not in json.dumps(note)


def _people_read(monkeypatch):
    """The people each reminder run reads (every live_rows of PersonModel)."""
    from zephyrex.extensions.genealogy import Reminders
    from zephyrex.extensions.genealogy.BLL_Genealogy import PersonModel

    read = []
    real = Reminders.live_rows

    def recording(model, registry, *args, **kwargs):
        rows = real(model, registry, *args, **kwargs)
        if model is PersonModel:
            read.extend(str(row.id) for row in rows)
        return rows

    monkeypatch.setattr(Reminders, "live_rows", recording)
    return read


def test_only_people_whose_day_may_be_due_are_read(server, monkeypatch):
    """A run reads the people whose birthday falls on a reminder day, not
    every person there is."""
    registry = server.app.state.model_registry
    send_reminders(registry, TODAY)  # whatever earlier tests left due
    owner = create_user(server)

    def person(name, birth_date):
        made = server.post(
            "/v1/person",
            json={"person": {"name": name, "birth_date": birth_date}},
            headers=_headers(owner),
        )
        assert made.status_code == 201, made.text
        return made.json()["person"]["id"]

    week = person("Week", "1990-06-14")
    today = person("Today", "--06-07")
    later = person("Later", "1990-03-03")
    near = person("Near", "1990-06-13")
    read = _people_read(monkeypatch)
    assert send_reminders(registry, TODAY) == 2
    assert {week, today} <= set(read)
    assert not {later, near} & set(read)


@pytest.mark.parametrize(
    "today, birth_date, expected",
    [
        # 29 February, in a year without one, falls on the 28th.
        (date(2027, 2, 21), "2000-02-29", "in a week"),
        (date(2027, 2, 28), "2000-02-29", "today"),
        # In a leap year it keeps its own day, and the 28th keeps its own.
        (date(2028, 2, 22), "2000-02-29", "in a week"),
        (date(2028, 2, 21), "2000-02-28", "in a week"),
    ],
)
def test_a_leap_day_birthday_is_still_found(server, today, birth_date, expected):
    registry = server.app.state.model_registry
    send_reminders(registry, today)  # whatever earlier tests left due
    owner = create_user(server)
    made = server.post(
        "/v1/person",
        json={"person": {"name": "Leap", "birth_date": birth_date}},
        headers=_headers(owner),
    )
    assert made.status_code == 201, made.text
    assert send_reminders(registry, today) == 1
    inbox = server.get("/v1/notifications", headers=_headers(owner)).json()[
        "notifications"
    ]
    assert [n["title"] for n in inbox] == [f"Leap’s birthday is {expected}"]


def test_an_anniversary_names_a_partner_with_no_birthday(server):
    """The partner's name is found though their birthday is never read."""
    registry = server.app.state.model_registry
    send_reminders(registry, TODAY)
    owner = create_user(server)
    me = server.post(
        "/v1/person",
        json={"person": {"name": "Me", "linked_user_id": owner.id}},
        headers=_headers(owner),
    ).json()["person"]["id"]
    sam = server.post(
        "/v1/person", json={"person": {"name": "Sam"}}, headers=_headers(owner)
    ).json()["person"]["id"]
    tie = server.post(
        "/v1/relationship",
        json={
            "relationship": {
                "person_id": me,
                "target_person_id": sam,
                "kind": "partnership",
                "valid_from": "2025-06-07T00:00:00",
            }
        },
        headers=_headers(owner),
    )
    assert tie.status_code == 201, tie.text
    assert send_reminders(registry, TODAY) == 1
    inbox = server.get("/v1/notifications", headers=_headers(owner)).json()[
        "notifications"
    ]
    assert [n["title"] for n in inbox] == ["Your anniversary with Sam is today"]


class _OneDatabase:
    """A model registry whose manager hands out sessions on one database."""

    def __init__(self, engine):
        from sqlalchemy.orm import Session

        manager = type("Manager", (), {"get_session": lambda _: Session(bind=engine)})
        self.DB = type("DB", (), {"manager": manager()})()


def test_reminders_are_sent_from_one_worker_only(tmp_path, monkeypatch):
    # Each worker starts every service; the sent check is a read before the
    # send, so two workers passing together would send a reminder twice.
    import asyncio

    from sqlalchemy import create_engine

    from zephyrex.database.StaticPermissions import ROOT_ID
    from zephyrex.extensions.genealogy import Reminders

    engine = create_engine(f"sqlite:///{tmp_path / 'server.sqlite'}")
    sent_by = []
    monkeypatch.setattr(
        Reminders, "send_reminders", lambda registry, today: sent_by.append(registry)
    )
    workers = [
        Reminders.ReminderService(ROOT_ID, _OneDatabase(engine), interval_seconds=0)
        for _ in range(2)
    ]

    async def run():
        tasks = []
        for worker in workers:
            worker.start()
            tasks.append(asyncio.create_task(worker.run_service_loop()))
        await asyncio.sleep(0.3)
        for worker in workers:
            worker.stop()
        await asyncio.gather(*tasks)

    try:
        asyncio.run(run())
    finally:
        engine.dispose()
    assert sent_by, "no worker sent"
    assert len({id(registry) for registry in sent_by}) == 1, "both workers sent"

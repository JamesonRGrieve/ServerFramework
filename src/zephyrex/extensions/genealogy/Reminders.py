# SPDX-License-Identifier: AGPL-3.0-or-later
"""Birthdays and anniversaries from a tree, sent as notifications.

Each account is reminded of the people in its own tree: their birthdays,
and the anniversaries of its own partnerships (from the tie's ``valid_from``).
A reminder goes a week ahead and on the day, through the auth_notifications
extension, once: its notification names the occasion and the lead, so a
second pass finds it and sends nothing.
"""

import asyncio
import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
)

from sqlalchemy import or_

from zephyrex.extensions.genealogy.Birthdays import Birthday, parse_birthday
from zephyrex.logic.RootAccess import live_rows, root_id
from zephyrex.lib.Logging import logger
from zephyrex.logic.AbstractService import AbstractService

# How many days ahead a reminder goes: a week before, and on the day.
LEAD_DAYS = (7, 0)
SERVICE_ID = "genealogy_reminders"
# The service looks every few hours; a reminder is sent once, so a busy day is harmless.
TICK_SECONDS = 6 * 60 * 60
REFERENCE_TYPE = "genealogy_reminder"
# Reminders checked per read: their owners and keys stay under SQLite's
# 999-parameter bound.
REMINDER_LOOKUP_BATCH = 400
FEBRUARY, LEAP_DAY, LAST_FEBRUARY_DAY = 2, 29, 28

Kind = Literal["birthday", "anniversary"]


@dataclass(frozen=True)
class Occasion:
    """A birthday or anniversary ``days`` from today, falling on ``on``;
    ``years`` old (or together) then, when the first year is known."""

    kind: Kind
    person_id: str
    name: str
    on: date
    days: int
    years: Optional[int]


def _yearly(origin: date, year: int) -> date:
    """``origin``'s day in ``year``: 29 February is kept on the 28th in other years."""
    if origin.month == FEBRUARY and origin.day == LEAP_DAY:
        try:
            return date(year, FEBRUARY, LEAP_DAY)
        except ValueError:
            return date(year, FEBRUARY, LAST_FEBRUARY_DAY)
    return origin.replace(year=year)


def next_occurrence(origin: date, today: date) -> date:
    """The next time (today included) ``origin``'s day comes round."""
    this_year = _yearly(origin, today.year)
    return this_year if this_year >= today else _yearly(origin, today.year + 1)


def occasion(
    kind: Kind,
    person_id: str,
    name: str,
    origin: date,
    today: date,
    year_known: bool = True,
) -> Occasion:
    """``origin``'s next occasion; with no ``year_known`` (a birthday without
    its year, ``origin`` standing in), it gives no age."""
    on = next_occurrence(origin, today)
    years = on.year - origin.year if year_known else 0
    return Occasion(
        kind, person_id, name, on, (on - today).days, years if years > 0 else None
    )


def due(occasions: Iterable[Occasion]) -> List[Occasion]:
    """The occasions a reminder is due for today."""
    return [found for found in occasions if found.days in LEAD_DAYS]


def reference(found: Occasion) -> str:
    """What names a reminder, so it is sent once."""
    return f"{found.kind}:{found.person_id}:{found.on.isoformat()}:{found.days}"


def message(found: Occasion) -> Tuple[str, str]:
    """A reminder's title and text."""
    when = "today" if found.days == 0 else "in a week"
    day = f"{found.on.strftime('%A')} {found.on.day} {found.on.strftime('%B')}"
    if found.kind == "birthday":
        turning = f" They turn {found.years}." if found.years is not None else ""
        return f"{found.name}’s birthday is {when}", f"On {day}.{turning}"
    together = (
        f" {found.years} year{'s' if found.years != 1 else ''} together."
        if found.years is not None
        else ""
    )
    return f"Your anniversary with {found.name} is {when}", f"On {day}.{together}"


def _as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.fromisoformat(str(value)).date()
    except ValueError:
        return None


def _birthday(value: Any) -> Optional[Birthday]:
    """A stored birth date (``YYYY-MM-DD`` or ``--MM-DD``); None for one
    that is not, which is logged rather than stopping everyone's reminders."""
    try:
        return parse_birthday(value)
    except ValueError:
        logger.warning("A person's birth date %r is not a date; no reminder", value)
        return None


def _due_day_suffixes(today: date) -> List[str]:
    """The ``-MM-DD`` endings of the birth dates whose birthday may be due
    today (on a ``LEAD_DAYS`` day): a stored birth date is canonical,
    ``YYYY-MM-DD`` or ``--MM-DD``, so its ending names its day. In a year
    without 29 February, the 28th also stands for it."""
    endings: Set[str] = set()
    for lead in LEAD_DAYS:
        day = today + timedelta(days=lead)
        endings.add(f"-{day.month:02d}-{day.day:02d}")
        if (
            day.month == FEBRUARY
            and day.day == LAST_FEBRUARY_DAY
            and not calendar.isleap(day.year)
        ):
            endings.add(f"-{FEBRUARY:02d}-{LEAP_DAY:02d}")
    return sorted(endings)


def occasions_for_all(model_registry: Any, today: date) -> Dict[str, List[Occasion]]:
    """Every account's occasions that may be due today, by account: the
    birthdays in its tree (not its own) falling on a reminder day, and the
    anniversaries of its own current partnerships. Only the people whose
    birthday falls on such a day are read, with the self persons and the
    due partners' names, not every person there is."""
    from zephyrex.extensions.genealogy.BLL_Genealogy import (
        PersonModel,
        RelationshipModel,
    )
    from zephyrex.extensions.genealogy.Relationships import PARTNERSHIP

    endings = _due_day_suffixes(today)
    found: Dict[str, List[Occasion]] = {}
    for person in live_rows(
        PersonModel,
        model_registry,
        where=lambda db: [
            or_(*(db.birth_date.like(f"%{ending}") for ending in endings))
        ],
    ):
        owner = person.created_by_user_id
        born = _birthday(person.birth_date)
        if owner is None or born is None or person.linked_user_id == owner:
            continue
        found.setdefault(owner, []).append(
            occasion(
                "birthday",
                str(person.id),
                person.name or "Someone",
                born.origin,
                today,
                year_known=born.year is not None,
            )
        )
    selves = {
        person.id
        for person in live_rows(
            PersonModel,
            model_registry,
            where=lambda db: [
                db.linked_user_id.isnot(None),
                db.linked_user_id == db.created_by_user_id,
            ],
        )
    }
    ties = live_rows(
        RelationshipModel,
        model_registry,
        where=lambda db: [
            db.kind == PARTNERSHIP,
            db.valid_from.isnot(None),
            db.valid_to.is_(None),
        ],
    )
    # The anniversaries due today, then their partners' names in a few reads.
    anniversaries: List[Tuple[str, str, date]] = []
    for tie in ties:
        began = _as_date(tie.valid_from)
        owner = tie.created_by_user_id
        if owner is None or began is None or tie.person_id not in selves:
            continue
        partner = tie.target_person_id
        if partner is None:  # A partnership always names someone; never guess.
            continue
        if occasion("anniversary", partner, "", began, today).days in LEAD_DAYS:
            anniversaries.append((owner, partner, began))
    names: Dict[str, str] = {}
    partners = sorted({str(partner) for _, partner, _ in anniversaries})
    for start in range(0, len(partners), REMINDER_LOOKUP_BATCH):
        batch = partners[start : start + REMINDER_LOOKUP_BATCH]
        for person in live_rows(
            PersonModel, model_registry, where=lambda db: [db.id.in_(batch)]
        ):
            names[str(person.id)] = person.name or "Someone"
    for owner, partner, began in anniversaries:
        found.setdefault(owner, []).append(
            occasion(
                "anniversary",
                partner,
                names.get(str(partner), "your partner"),
                began,
                today,
            )
        )
    return found


def send_reminders(model_registry: Any, today: date) -> int:
    """Send today's due reminders that have not been sent; answers how many went."""
    from zephyrex.extensions.auth_notifications.BLL_Auth_Notifications import (
        NotificationModel,
        notify,
    )

    root = root_id()
    notifications = NotificationModel.DB(model_registry.DB.manager.Base)
    pending = [
        (owner, found)
        for owner, occasions in occasions_for_all(model_registry, today).items()
        for found in due(occasions)
    ]
    # What was sent before: one read per REMINDER_LOOKUP_BATCH reminders, not
    # one per reminder (a deleted notification still counts as sent).
    already: Set[Tuple[str, str]] = set()
    for start in range(0, len(pending), REMINDER_LOOKUP_BATCH):
        batch = pending[start : start + REMINDER_LOOKUP_BATCH]
        for row in (
            notifications.list(
                requester_id=root,
                model_registry=model_registry,
                filters=[
                    notifications.user_id.in_(sorted({o for o, _ in batch})),
                    notifications.reference_type == REFERENCE_TYPE,
                    notifications.reference_id.in_(
                        sorted({reference(f) for _, f in batch})
                    ),
                ],
                return_type="dto",
                override_dto=NotificationModel,
            )
            or []
        ):
            already.add((str(row.user_id), str(row.reference_id)))
    sent = 0
    for owner, found in pending:
        key = reference(found)
        if (str(owner), key) in already:
            continue
        title, content = message(found)
        notify(model_registry, owner, title, content, REFERENCE_TYPE, key)
        already.add((str(owner), key))
        sent += 1
    return sent


class ReminderService(AbstractService):
    """Sends the day's birthday and anniversary reminders, as ROOT.

    Once per server: the sent check is a read before the send, so two
    workers passing together would both find a reminder unsent and send it
    twice."""

    once_per_server = True

    def __init__(
        self,
        requester_id: str,
        model_registry: Any,
        interval_seconds: int = TICK_SECONDS,
        **kwargs: Any,
    ):
        super().__init__(
            requester_id=requester_id,
            interval_seconds=interval_seconds,
            service_id=SERVICE_ID,
            **kwargs,
        )
        self.model_registry = model_registry

    async def update(self) -> None:
        today = datetime.now(timezone.utc).date()
        try:
            sent = await asyncio.to_thread(send_reminders, self.model_registry, today)
        except Exception as exc:  # the database is away: try again next tick
            logger.warning(
                "genealogy: reminders failed (%s: %s)", type(exc).__name__, exc
            )
            return
        if sent:
            logger.info("genealogy: sent %s reminder(s)", sent)

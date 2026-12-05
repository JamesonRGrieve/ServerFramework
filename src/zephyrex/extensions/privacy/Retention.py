# SPDX-License-Identifier: AGPL-3.0-or-later
"""The erasure settings and the retention decision (no models: an extension
registering an eraser imports this without binding privacy's tables).
See ``BLL_Retention`` for what they mean."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Union

from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger

MODE_SETTING = "PRIVACY_ERASURE"
RETAIN_SETTING = "PRIVACY_ERASURE_RETAIN"
IMMEDIATE = "immediate"
OFF = "off"
FOREVER = "forever"

# None: erase now. A timedelta: keep that long. FOREVER: never erase.
Retention = Union[None, timedelta, str]
# When a kept-back eraser runs: a moment, or FOREVER.
Due = Union[datetime, str]


# -- Settings -----------------------------------------------------------------


def erasure_mode() -> str:
    """``immediate`` or ``off``; anything else is refused."""
    value = str(env(MODE_SETTING) or "").strip().lower() or IMMEDIATE
    if value not in (IMMEDIATE, OFF):
        raise ValueError(
            f"{MODE_SETTING} must be {IMMEDIATE!r} or {OFF!r} (got {value!r})"
        )
    return value


def parse_retain(value: str) -> Dict[str, Retention]:
    """``PRIVACY_ERASURE_RETAIN``'s value as eraser -> how long; a malformed
    entry, a duplicate or a non-positive number of days is refused."""
    kept: Dict[str, Retention] = {}
    for item in value.split(","):
        if not item.strip():
            continue
        name, sep, days = (part.strip() for part in item.partition("="))
        if not sep or not name:
            raise ValueError(
                f"{RETAIN_SETTING}: {item.strip()!r} is not name=days or name=forever"
            )
        if name in kept:
            raise ValueError(f"{RETAIN_SETTING} names {name!r} twice")
        if days.lower() == FOREVER:
            kept[name] = FOREVER
        elif days.isdigit() and int(days) >= 1:
            kept[name] = timedelta(days=int(days))
        else:
            raise ValueError(
                f"{RETAIN_SETTING}: {name!r} must be kept a whole number of days, "
                f"at least 1, or {FOREVER!r} (got {days!r})"
            )
    return kept


def retention_from_setting(eraser: str, user_id: str) -> Retention:
    """The default answer: ``PRIVACY_ERASURE_RETAIN``, the same for everyone."""
    return parse_retain(str(env(RETAIN_SETTING) or "")).get(eraser)


_resolver: Callable[[str, str], Retention] = retention_from_setting


def set_retention_for(fn: Optional[Callable[[str, str], Retention]]) -> None:
    """Decide retention with ``fn(eraser, user_id)`` instead of the setting
    (``None`` restores the setting). It answers None (erase now), a
    timedelta (keep that long) or ``FOREVER``."""
    global _resolver
    _resolver = fn or retention_from_setting


def retention_for(eraser: str, user_id: str) -> Retention:
    """How long ``eraser``'s data about ``user_id`` is kept after the account
    is deleted. An answer that fails, or makes no sense, keeps it for good:
    a mistake never erases what a law may say to keep."""
    try:
        answer = _resolver(eraser, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "retention_for(%s, %s) failed (%s: %s); its data is kept for good",
            eraser,
            user_id,
            type(exc).__name__,
            exc,
        )
        return FOREVER
    if answer is None or answer == FOREVER:
        return answer
    if isinstance(answer, timedelta) and answer >= timedelta(0):
        return answer or None
    logger.error(
        "retention_for(%s, %s) answered %r, not None, a timedelta or %r; "
        "its data is kept for good",
        eraser,
        user_id,
        answer,
        FOREVER,
    )
    return FOREVER


def configuration_problems(registered: List[str], sign_in: List[str]) -> List[str]:
    """What is wrong with the erasure settings, given the erasers registered
    and those that sign an account out (never retained)."""
    problems: List[str] = []
    try:
        erasure_mode()
    except ValueError as exc:
        problems.append(str(exc))
    try:
        retained = parse_retain(str(env(RETAIN_SETTING) or ""))
    except ValueError as exc:
        return [*problems, str(exc)]
    for name in retained:
        if name in sign_in:
            problems.append(
                f"{RETAIN_SETTING} names {name!r}, which signs the account out: "
                "sign-in records always go with the account"
            )
        elif name not in registered:
            problems.append(
                f"{RETAIN_SETTING} names {name!r}, which no extension registered "
                f"as an eraser (registered: {', '.join(sorted(registered)) or 'none'})"
            )
    return problems


def as_utc(moment: datetime) -> datetime:
    """``moment`` as an aware UTC time (the database hands back naive UTC)."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def due_from(retention: Retention, now: datetime) -> Due:
    """When data kept for ``retention`` from ``now`` is erased."""
    if retention == FOREVER:
        return FOREVER
    if isinstance(retention, timedelta):
        return now + retention
    return now

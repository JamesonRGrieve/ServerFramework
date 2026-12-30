# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests for RetentionService legal-hold release semantics (Item 56 — task 2)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Sequence

import pytest
from fastapi import HTTPException

from zephyrex.extensions.audit_retention.BLL_RetentionPolicy import RetentionPolicy
from zephyrex.extensions.audit_retention.BLL_RetentionService import (
    RetentionRegistration,
    RetentionService,
)
from zephyrex.extensions.audit_retention.MemoryHolds import MemoryHolds
from zephyrex.lib.Environment import env


def _row(idx: int, age_days: int, now: datetime) -> Dict[str, Any]:
    return {
        "id": f"row-{idx}",
        "created_at": (now - timedelta(days=age_days)).isoformat(),
    }


class _Bucket:
    def __init__(self, rows: Sequence[Dict[str, Any]]) -> None:
        self._rows: List[Dict[str, Any]] = list(rows)
        self.archive_calls: List[Dict[str, Any]] = []

    def expired_query(self, cutoff: datetime) -> List[Dict[str, Any]]:
        return [
            r for r in self._rows if datetime.fromisoformat(r["created_at"]) < cutoff
        ]

    def archive(self, rows: Sequence[Dict[str, Any]], target: str) -> bool:
        self.archive_calls.extend(rows)
        return True

    def delete(self, rows: Sequence[Dict[str, Any]]) -> int:
        ids = {r["id"] for r in rows}
        before = len(self._rows)
        self._rows = [r for r in self._rows if r["id"] not in ids]
        return before - len(self._rows)

    @property
    def remaining(self) -> List[Dict[str, Any]]:
        return list(self._rows)


def _held_service(**options: Any) -> RetentionService:
    """A service with no registration and a hold in place on each class these
    tests release."""
    holds = MemoryHolds()
    for name in ("a", "b", "audit_login"):
        holds.place(name, "case", "root")
    return RetentionService(registrations=[], holds=holds, **options)


def test_release_legal_hold_marks_registration_as_released():
    svc = _held_service()
    svc.release_legal_hold(
        "audit_login", reason="case-closed", requester_id=env("ROOT_ID")
    )
    assert svc.is_released("audit_login")
    assert svc.list_released() == ["audit_login"]


def test_release_legal_hold_emits_audit_event():
    captured: List[Dict[str, Any]] = []
    svc = _held_service(audit_emit=captured.append)

    event_id = svc.release_legal_hold(
        "audit_login",
        reason="subpoena lifted 2026-04-30",
        requester_id=env("ROOT_ID"),
    )

    assert isinstance(event_id, str) and event_id
    assert len(captured) == 1
    evt = captured[0]
    assert evt["event_class"] == "retention_legal_hold_release"
    assert evt["registration_name"] == "audit_login"
    assert evt["reason"] == "subpoena lifted 2026-04-30"
    assert evt["requester_id"] == env("ROOT_ID")
    assert evt["event_id"] == event_id
    assert evt["retention_policy"]["window"] == "forever"


def test_run_pass_bypasses_legal_hold_when_released():
    now = datetime(2026, 4, 30, tzinfo=timezone.utc)
    bucket = _Bucket([_row(i, 90, now) for i in range(3)])

    svc = RetentionService(
        holds=MemoryHolds(),
        registrations=[
            RetentionRegistration(
                name="audit_subpoena",
                policy=RetentionPolicy(
                    window="30d",
                    archive_to="s3://audit/",
                    legal_hold="case_2026_q1",
                ),
                expired_query=bucket.expired_query,
                delete=bucket.delete,
                archive=bucket.archive,
            )
        ],
        clock=lambda: now,
    )

    svc.release_legal_hold(
        "audit_subpoena", reason="case closed", requester_id=env("ROOT_ID")
    )

    [report] = svc.run_pass()

    assert report.archived_count == 3
    assert report.purged_count == 3
    assert report.skipped_due_to_legal_hold == 0
    assert bucket.remaining == []


def test_run_pass_still_holds_when_not_released():
    """Sanity check: without release, the existing legal-hold suppression
    still applies."""
    now = datetime(2026, 4, 30, tzinfo=timezone.utc)
    bucket = _Bucket([_row(i, 90, now) for i in range(3)])

    svc = RetentionService(
        holds=MemoryHolds(),
        registrations=[
            RetentionRegistration(
                name="audit_subpoena",
                policy=RetentionPolicy(
                    window="30d",
                    archive_to="s3://audit/",
                    legal_hold="case_2026_q1",
                ),
                expired_query=bucket.expired_query,
                delete=bucket.delete,
                archive=bucket.archive,
            )
        ],
        clock=lambda: now,
    )

    [report] = svc.run_pass()

    assert report.skipped_due_to_legal_hold == 3
    assert report.purged_count == 0
    assert len(bucket.remaining) == 3


def test_clear_release_re_engages_hold():
    now = datetime(2026, 4, 30, tzinfo=timezone.utc)
    bucket = _Bucket([_row(i, 90, now) for i in range(2)])

    svc = RetentionService(
        holds=MemoryHolds(),
        registrations=[
            RetentionRegistration(
                name="audit_subpoena",
                policy=RetentionPolicy(
                    window="30d",
                    archive_to="s3://audit/",
                    legal_hold="case_xyz",
                ),
                expired_query=bucket.expired_query,
                delete=bucket.delete,
                archive=bucket.archive,
            )
        ],
        clock=lambda: now,
    )

    svc.release_legal_hold(
        "audit_subpoena", reason="temporary release", requester_id=env("ROOT_ID")
    )
    assert svc.is_released("audit_subpoena")

    svc.reengage_legal_hold("audit_subpoena", requester_id=env("ROOT_ID"))
    assert not svc.is_released("audit_subpoena")

    [report] = svc.run_pass()
    assert report.skipped_due_to_legal_hold == 2
    assert report.purged_count == 0
    assert len(bucket.remaining) == 2


def test_release_is_scoped_to_registration_name():
    svc = _held_service()
    svc.release_legal_hold("a", reason="x", requester_id=env("ROOT_ID"))
    assert svc.is_released("a")
    assert not svc.is_released("b")


def test_only_a_released_hold_is_put_back():
    svc = _held_service()
    for name, code in (("never-held", 404), ("a", 409)):
        with pytest.raises(HTTPException) as refused:
            svc.reengage_legal_hold(name, requester_id=env("ROOT_ID"))
        assert refused.value.status_code == code


def test_a_release_that_cannot_be_audited_releases_nothing():
    """Fail closed: lifting a hold on held data is never done unrecorded.
    The audit failure refuses the release, the hold stays in force, and the
    next pass still keeps the held rows."""
    from zephyrex.extensions.audit_retention import BLL_RetentionService as service

    now = datetime(2026, 4, 30, tzinfo=timezone.utc)
    bucket = _Bucket([_row(i, 90, now) for i in range(2)])

    def boom(_payload):
        raise RuntimeError("audit pipe broke")

    svc = RetentionService(
        holds=MemoryHolds(),
        registrations=[
            RetentionRegistration(
                name="a",
                policy=RetentionPolicy(
                    window="30d", archive_to="s3://audit/", legal_hold="case"
                ),
                expired_query=bucket.expired_query,
                delete=bucket.delete,
                archive=bucket.archive,
            )
        ],
        audit_emit=boom,
        clock=lambda: now,
    )
    with pytest.raises(service.LegalHoldReleaseUnaudited) as refused:
        svc.release_legal_hold("a", reason="x", requester_id=env("ROOT_ID"))
    assert isinstance(refused.value.__cause__, RuntimeError)
    assert not svc.is_released("a")
    assert svc.list_released() == []
    [report] = svc.run_pass()
    assert report.skipped_due_to_legal_hold == 2 and report.purged_count == 0
    assert len(bucket.remaining) == 2


def test_an_audit_failure_leaves_an_earlier_release_alone():
    """A failed re-release neither adds nor drops a release made before."""
    from zephyrex.extensions.audit_retention import BLL_RetentionService as service

    calls: List[Dict[str, Any]] = []

    def flaky(payload):
        calls.append(payload)
        if len(calls) > 1:
            raise RuntimeError("audit pipe broke")

    svc = _held_service(audit_emit=flaky)
    svc.release_legal_hold("a", reason="first", requester_id=env("ROOT_ID"))
    with pytest.raises(service.LegalHoldReleaseUnaudited):
        svc.release_legal_hold("b", reason="second", requester_id=env("ROOT_ID"))
    assert svc.list_released() == ["a"]


def test_a_release_is_audited_before_it_takes_effect():
    """Characterization of the success path: the event is recorded, then
    the registration is released."""
    seen: List[bool] = []
    svc: RetentionService

    def emit(payload):
        seen.append(svc.is_released(payload["registration_name"]))

    svc = _held_service(audit_emit=emit)
    event_id = svc.release_legal_hold("a", reason="x", requester_id=env("ROOT_ID"))
    assert isinstance(event_id, str) and event_id
    assert seen == [False]
    assert svc.is_released("a")


def test_an_unaudited_release_warns_naming_the_hold_and_requester():
    """No audit_emit configured: the hold's own row records the release
    (refusing would break deployments without an auditor), and the log says
    that nothing else does."""
    from zephyrex.lib.Logging import logger

    warnings: List[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        svc = _held_service()
        svc.release_legal_hold("audit_login", reason="x", requester_id=env("ROOT_ID"))
    finally:
        logger.remove(sink)
    assert svc.is_released("audit_login")
    unaudited = [line for line in warnings if "no audit_emit" in line]
    assert len(unaudited) == 1
    assert "audit_login" in unaudited[0] and env("ROOT_ID") in unaudited[0]


def test_an_audited_release_does_not_warn():
    from zephyrex.lib.Logging import logger

    warnings: List[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        svc = _held_service(audit_emit=lambda _payload: None)
        svc.release_legal_hold("audit_login", reason="x", requester_id=env("ROOT_ID"))
    finally:
        logger.remove(sink)
    assert not [line for line in warnings if "no audit_emit" in line]


def test_make_retention_scheduled_service_exposes_inner():
    from zephyrex.extensions.audit_retention.BLL_RetentionService import (
        make_retention_scheduled_service,
    )

    scheduled = make_retention_scheduled_service(
        service_id="retention-test-2",
        interval_seconds=86400,
        registrations=[],
        holds=MemoryHolds(),
    )

    assert hasattr(scheduled, "retention_service")
    assert isinstance(scheduled.retention_service, RetentionService)


def test_a_release_that_fails_after_its_event_is_corrected_in_the_audit():
    """The event goes out first; the hold then stays, so a second event with
    the same id says that the release did not happen."""

    class ReadOnly(MemoryHolds):
        def release(self, class_name: str, reason: str, by: str) -> None:
            raise RuntimeError("database went read-only")

    holds = ReadOnly()
    holds.place("a", "case", "root")
    events: List[Dict[str, Any]] = []
    svc = RetentionService(registrations=[], holds=holds, audit_emit=events.append)
    with pytest.raises(RuntimeError):
        svc.release_legal_hold("a", reason="x", requester_id=env("ROOT_ID"))
    assert [event["event_class"] for event in events] == [
        "retention_legal_hold_release",
        "retention_legal_hold_release_failed",
    ]
    assert events[0]["event_id"] == events[1]["event_id"]
    assert events[1]["failure"] == "RuntimeError"
    assert not svc.is_released("a")

# SPDX-License-Identifier: AGPL-3.0-or-later
"""lib/PendingRows: a pending row is claimed once, and lapsed rows of every
registered model are swept by one throttled sweep."""

import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Iterator, List

import pytest
from sqlalchemy import Column, DateTime, String, create_engine, select
from sqlalchemy.orm import declarative_base, sessionmaker

from zephyrex.lib import PendingRows
from zephyrex.lib.PendingRows import (
    SWEEP_INTERVAL,
    claim_once,
    register_lapsed_rows,
    reset_sweeps,
    sweep_if_due,
    sweep_lapsed,
)

Base: Any = declarative_base()


class _Ticket(Base):
    __tablename__ = "pending_rows_test_tickets"
    id = Column(String, primary_key=True)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True)
    deleted_at = Column(DateTime, nullable=True)


class TicketModel:
    """Stands for a pydantic model: ``DB(Base)`` names its table."""

    @staticmethod
    def DB(base: Any) -> Any:
        return _Ticket


class UnboundModel:
    @staticmethod
    def DB(base: Any) -> Any:
        raise AssertionError("an unbound model's table is never asked for")


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[Any]:
    # A file database: each session takes its own connection, as each request
    # does, so racing claims are separate transactions the database orders.
    engine = create_engine(
        f"sqlite:///{tmp_path / 'pending.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(PendingRows, "_LAPSING", {})
    register_lapsed_rows(TicketModel)
    register_lapsed_rows(UnboundModel)
    reset_sweeps()
    yield SimpleNamespace(
        DB=SimpleNamespace(session=sessions, manager=SimpleNamespace(Base=Base)),
        bound_models=[TicketModel],
        sessions=sessions,
    )
    reset_sweeps()
    engine.dispose()


def _add(registry: Any, row_id: str, expires_at: datetime, **extra: Any) -> None:
    with registry.sessions() as session:
        session.add(
            _Ticket(id=row_id, expires_at=expires_at.replace(tzinfo=None), **extra)
        )
        session.commit()


def _ids(registry: Any) -> List[str]:
    with registry.sessions() as session:
        return sorted(session.scalars(select(_Ticket.id)))


def test_a_row_is_claimed_once(registry: Any) -> None:
    _add(registry, "t1", NOW + timedelta(minutes=5))
    assert claim_once(registry, _Ticket, "t1", "consumed_at", NOW)
    assert not claim_once(registry, _Ticket, "t1", "consumed_at", NOW)


def test_of_racing_claims_exactly_one_wins(registry: Any) -> None:
    _add(registry, "t1", NOW + timedelta(minutes=5))
    results: List[bool] = []
    start = threading.Barrier(8)

    def claim() -> None:
        start.wait()
        results.append(claim_once(registry, _Ticket, "t1", "consumed_at", NOW))

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 8, "a claim raised instead of answering"
    assert results.count(True) == 1


def test_a_deleted_or_missing_row_is_not_claimed(registry: Any) -> None:
    _add(registry, "gone", NOW + timedelta(minutes=5), deleted_at=NOW)
    assert not claim_once(registry, _Ticket, "gone", "consumed_at", NOW)
    assert not claim_once(registry, _Ticket, "never", "consumed_at", NOW)


def test_the_sweep_removes_only_lapsed_rows_of_bound_models(registry: Any) -> None:
    _add(registry, "lapsed", NOW - timedelta(seconds=1))
    _add(registry, "spent", NOW - timedelta(minutes=1), consumed_at=NOW)
    _add(registry, "live", NOW + timedelta(minutes=1))
    assert sweep_lapsed(registry, NOW) == 2
    assert _ids(registry) == ["live"]


def test_the_sweep_runs_at_most_once_an_interval(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sweeps: List[datetime] = []
    monkeypatch.setattr(
        PendingRows, "sweep_lapsed", lambda _registry, now: sweeps.append(now)
    )
    sweep_if_due(registry, NOW)
    sweep_if_due(registry, NOW + SWEEP_INTERVAL / 2)
    assert len(sweeps) == 1
    sweep_if_due(registry, NOW + SWEEP_INTERVAL)
    assert len(sweeps) == 2


def test_a_failed_sweep_is_not_raised(
    registry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(_registry: Any, now: datetime) -> int:
        raise RuntimeError("database away")

    monkeypatch.setattr(PendingRows, "sweep_lapsed", failing)
    sweep_if_due(registry, NOW)


@pytest.mark.parametrize(
    "module, model",
    [
        (
            "zephyrex.extensions.oauth_consumer.BLL_OAuthConsumer",
            "OAuthLoginStateModel",
        ),
        (
            "zephyrex.extensions.saml_provider.BLL_SAMLProvider",
            "SamlPendingRequestModel",
        ),
        (
            "zephyrex.extensions.auth_mfa.BLL_Auth_MFA",
            "MultifactorEmailCodeModel",
        ),
        (
            "zephyrex.extensions.webauthn_consumer.BLL_WebAuthnConsumer",
            "WebAuthnCeremonyModel",
        ),
    ],
)
def test_the_flows_register_their_pending_rows(module: str, model: str) -> None:
    import importlib

    importlib.import_module(module)
    assert model in PendingRows._LAPSING

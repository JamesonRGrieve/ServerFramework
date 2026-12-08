# SPDX-License-Identifier: AGPL-3.0-or-later
"""Persisted quotas against a real database: consumption is all or none and
decided by the database, so consumers with no memory in common cannot take
more than a quota holds; a true-up never goes below zero; rotation charges
the persisted spend caps itself; and the token ledger shares one budget
across ledgers."""

import threading
import uuid
from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.quota.BLL_Quota import QuotaExhaustedError, derive_period_key
from zephyrex.extensions.quota.BLL_QuotaLedger import (
    PersistedUsdQuota,
    QuotaModel,
    adjust,
    consume,
    persisted_usd_quota,
    quotas_for,
    usd_micros,
)
from zephyrex.extensions.quota.EXT_Quota import EXT_Quota
from zephyrex.lib.Environment import env

USER = "11111111-1111-4111-8111-111111111111"
TEAM = "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize(
    "dollars, micros",
    [
        ("0", 0),
        ("1", 1_000_000),
        ("0.0000001", 1),
        ("0.25", 250_000),
        ("2147.49", 2_147_490_000),
    ],
)
def test_dollars_become_whole_millionths_rounded_up(dollars: str, micros: int) -> None:
    assert usd_micros(Decimal(dollars)) == micros


@pytest.mark.parametrize("bad", ["NaN", "Infinity"])
def test_a_non_amount_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        usd_micros(Decimal(bad))


class TestQuotaLedger(ExtensionServerMixin):
    extension_class = EXT_Quota

    @pytest.fixture
    def ability(self) -> str:
        """An ability no other test caps."""
        return f"test-{uuid.uuid4().hex[:10]}"

    @staticmethod
    def _quota(model_registry: Any, ability: str, **fields: Any) -> Any:
        fields.setdefault("period", "month")
        fields.setdefault("period_key", derive_period_key(fields["period"]))
        db = QuotaModel.DB(model_registry.DB.manager.Base)
        return db.create(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            return_type="dto",
            override_dto=QuotaModel,
            ability=ability,
            **fields,
        )

    @staticmethod
    def _now(model_registry: Any, row: Any) -> Any:
        db = QuotaModel.DB(model_registry.DB.manager.Base)
        return db.get(
            requester_id=env("ROOT_ID"),
            model_registry=model_registry,
            return_type="dto",
            override_dto=QuotaModel,
            id=row.id,
        )

    # -- consume ------------------------------------------------------------

    def test_consumption_stops_at_the_limit(self, model_registry, ability) -> None:
        row = self._quota(model_registry, ability, user_id=USER, unit_limit=3)
        consume(model_registry, [row], amount=2)
        consume(model_registry, [row], amount=1)
        with pytest.raises(QuotaExhaustedError) as refused:
            consume(model_registry, [row], amount=1)
        assert refused.value.ability == ability
        assert refused.value.scope == f"user:{USER}"
        assert self._now(model_registry, row).consumed == 3

    def test_all_or_none_across_rows(self, model_registry, ability) -> None:
        roomy = self._quota(model_registry, ability, user_id=USER, unit_limit=100)
        tight = self._quota(model_registry, ability, team_id=TEAM, unit_limit=1)
        with pytest.raises(QuotaExhaustedError) as refused:
            consume(model_registry, [roomy, tight], amount=2)
        assert refused.value.scope == f"team:{TEAM}"
        # The roomy row gave nothing either: the refusal rolled it back.
        assert self._now(model_registry, roomy).consumed == 0
        assert self._now(model_registry, tight).consumed == 0

    def test_spend_caps_in_millionths(self, model_registry, ability) -> None:
        row = self._quota(
            model_registry, ability, user_id=USER, limit_usd_micros=usd_micros("1.00")
        )
        consume(model_registry, [row], usd=Decimal("0.75"))
        with pytest.raises(QuotaExhaustedError):
            consume(model_registry, [row], usd=Decimal("0.250001"))
        consume(model_registry, [row], usd=Decimal("0.25"))
        assert self._now(model_registry, row).consumed_usd_micros == 1_000_000

    def test_a_spend_past_32_bits_of_millionths_is_kept(
        self, model_registry, ability
    ) -> None:
        big = usd_micros("5000")  # past 2**31 millionths
        row = self._quota(model_registry, ability, user_id=USER, limit_usd_micros=big)
        consume(model_registry, [row], usd=Decimal("4999.99"))
        assert self._now(model_registry, row).consumed_usd_micros == usd_micros(
            "4999.99"
        )

    def test_an_unset_limit_caps_nothing(self, model_registry, ability) -> None:
        row = self._quota(model_registry, ability, user_id=USER)
        consume(model_registry, [row], amount=10**6, usd=Decimal("10"))
        assert self._now(model_registry, row).consumed == 10**6

    def test_a_deleted_quota_refuses(self, model_registry, ability) -> None:
        row = self._quota(model_registry, ability, user_id=USER, unit_limit=10)
        QuotaModel.DB(model_registry.DB.manager.Base).delete(
            requester_id=env("ROOT_ID"), model_registry=model_registry, id=row.id
        )
        with pytest.raises(QuotaExhaustedError):
            consume(model_registry, [row], amount=1)

    def test_a_negative_consumption_is_refused(self, model_registry, ability) -> None:
        row = self._quota(model_registry, ability, user_id=USER, unit_limit=10)
        for amount, usd in ((-1, 0), (0, Decimal("-0.01"))):
            with pytest.raises(ValueError):
                consume(model_registry, [row], amount=amount, usd=usd)
        assert self._now(model_registry, row).consumed == 0

    def test_consumers_with_nothing_in_common_cannot_overspend(
        self, model_registry, ability
    ) -> None:
        """Eight consumers race for a quota of five, each with its own copy
        of the row (as separate processes would have): the database lets
        exactly five through."""
        row = self._quota(model_registry, ability, user_id=USER, unit_limit=5)
        copies = [quotas_for(model_registry, USER, None, ability) for _ in range(8)]
        granted: List[int] = []
        refused: List[BaseException] = []
        start = threading.Barrier(len(copies))

        def take(mine: List[Any]) -> None:
            start.wait()
            try:
                consume(model_registry, mine, amount=1)
                granted.append(1)
            except BaseException as error:  # noqa: BLE001 - every refusal counts
                refused.append(error)

        threads = [threading.Thread(target=take, args=(c,)) for c in copies]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        consumed = self._now(model_registry, row).consumed
        assert consumed == len(granted) <= 5
        # A refusal is the cap (or a busy database, which also refuses).
        assert len(granted) + len(refused) == 8
        assert len(granted) == 5 or any(
            not isinstance(e, QuotaExhaustedError) for e in refused
        )

    # -- matching -------------------------------------------------------------

    def test_what_applies_to_a_caller(self, model_registry, ability) -> None:
        mine = self._quota(model_registry, ability, user_id=USER, unit_limit=1)
        team = self._quota(model_registry, ability, team_id=TEAM, unit_limit=1)
        both = self._quota(
            model_registry, ability, user_id=USER, team_id=TEAM, unit_limit=1
        )
        self._quota(model_registry, ability, user_id=str(uuid.uuid4()), unit_limit=1)
        self._quota(model_registry, ability, team_id=str(uuid.uuid4()), unit_limit=1)
        self._quota(
            model_registry, ability, user_id=USER, unit_limit=1, period_key="1999-01"
        )
        self._quota(model_registry, f"{ability}-other", user_id=USER, unit_limit=1)

        def ids(user: Optional[str], team_id: Optional[str]) -> set:
            return {r.id for r in quotas_for(model_registry, user, team_id, ability)}

        assert ids(USER, TEAM) == {mine.id, team.id, both.id}
        assert ids(USER, None) == {mine.id}
        assert ids(None, TEAM) == {team.id}
        assert ids(None, None) == set()

    # -- adjust ---------------------------------------------------------------

    def test_a_true_up_charges_or_refunds_never_below_zero(
        self, model_registry, ability
    ) -> None:
        row = self._quota(
            model_registry,
            ability,
            user_id=USER,
            unit_limit=10,
            limit_usd_micros=usd_micros("1"),
        )
        consume(model_registry, [row], amount=4, usd=Decimal("0.40"))
        adjust(model_registry, [row], amount=3, usd=Decimal("0.70"))  # past the cap
        now = self._now(model_registry, row)
        assert (now.consumed, now.consumed_usd_micros) == (7, 1_100_000)
        adjust(model_registry, [row], amount=-100, usd=Decimal("-5"))
        now = self._now(model_registry, row)
        assert (now.consumed, now.consumed_usd_micros) == (0, 0)

    # -- the spend caps a rotation uses ----------------------------------------

    def test_persisted_usd_quota_is_none_without_a_cap(
        self, model_registry, ability
    ) -> None:
        assert persisted_usd_quota(model_registry, USER, None, ability) is None
        self._quota(model_registry, ability, user_id=USER, unit_limit=5)
        assert persisted_usd_quota(model_registry, USER, None, ability) is None
        assert persisted_usd_quota(model_registry, USER, None, None) is None

    def test_reserve_settle_and_release(self, model_registry, ability) -> None:
        row = self._quota(
            model_registry, ability, user_id=USER, limit_usd_micros=usd_micros("1")
        )
        held = persisted_usd_quota(model_registry, USER, None, ability)
        assert isinstance(held, PersistedUsdQuota)
        assert held.limit_usd == Decimal("1")
        held.reserve(Decimal("0.60"))
        with pytest.raises(QuotaExhaustedError):
            other = persisted_usd_quota(model_registry, USER, None, ability)
            assert other is not None
            other.reserve(Decimal("0.50"))
        held.settle(Decimal("0.20"))  # cost less than held: the rest comes back
        assert self._now(model_registry, row).consumed_usd_micros == 200_000
        held.reserve(Decimal("0.70"))
        held.release()  # the call failed
        assert self._now(model_registry, row).consumed_usd_micros == 200_000

    def test_a_rotation_charges_the_persisted_cap_itself(
        self, model_registry, ability, monkeypatch
    ) -> None:
        """Production passes no usd_quota: the rotation finds the caller's
        persisted cap, holds the estimate, charges the cost, refuses at the
        cap, and gives back what a failed call held."""
        from zephyrex.extensions.billing.BLL_CostModel import ConstantCostModel
        from zephyrex.logic.BLL_Providers import RotationManager
        from zephyrex.logic.RotationTestDoubles import fake_rotation_manager

        row = self._quota(
            model_registry, ability, user_id=USER, limit_usd_micros=usd_micros("1")
        )
        provider = MagicMock()
        provider.name = "prov-A"
        provider.provider_class = type(
            "P", (), {"cost_model": ConstantCostModel(per_call_usd=Decimal("0.40"))}
        )
        rm = fake_rotation_manager(monkeypatch, [provider])
        looked_up: List[Optional[str]] = []

        def persisted(self: Any, wanted: Optional[str]) -> Any:
            looked_up.append(wanted)
            return persisted_usd_quota(model_registry, USER, None, wanted)

        monkeypatch.setattr(RotationManager, "_persisted_usd_quota", persisted)

        assert rm.rotate(lambda inst: "ok", ability=ability) == "ok"
        assert rm.rotate(lambda inst: "ok", ability=ability) == "ok"
        assert looked_up == [ability, ability]
        assert self._now(model_registry, row).consumed_usd_micros == 800_000
        with pytest.raises(QuotaExhaustedError):
            rm.rotate(lambda inst: "ok", ability=ability)
        assert self._now(model_registry, row).consumed_usd_micros == 800_000

        def broken(inst: Any) -> Any:
            raise RuntimeError("provider down")

        adjust(model_registry, [row], usd=Decimal("-0.80"))
        with pytest.raises(Exception):
            rm.rotate(broken, ability=ability)
        # What the failed call held was given back.
        assert self._now(model_registry, row).consumed_usd_micros == 0

    # -- the token ledger --------------------------------------------------------

    def test_token_ledgers_share_one_persisted_budget(
        self, model_registry, ability
    ) -> None:
        from zephyrex.extensions.ai.AIQuota import PersistedTokenQuotaLedger

        overall = self._quota(model_registry, ability, user_id=USER, unit_limit=100)
        per_model = self._quota(
            model_registry, f"{ability}:gpt", user_id=USER, unit_limit=40
        )
        first = PersistedTokenQuotaLedger(model_registry, USER, ability=ability)
        second = PersistedTokenQuotaLedger(model_registry, USER, ability=ability)
        first.reserve("gpt", 30)
        with pytest.raises(QuotaExhaustedError) as refused:
            second.reserve("gpt", 20)  # 50 > the model's 40
        assert refused.value.scope == "model:gpt"
        second.reserve("other", 60)  # no model row: only the overall caps it
        with pytest.raises(QuotaExhaustedError) as refused:
            first.reserve("other", 20)  # 110 > 100
        assert refused.value.scope == "overall"
        assert (first.overall_remaining(), second.model_remaining("gpt")) == (10, 10)
        assert first.model_remaining("other") is None
        first.reconcile("gpt", 30, 5)  # used 5 of the 30 held
        assert self._now(model_registry, overall).consumed == 65
        assert self._now(model_registry, per_model).consumed == 5

    def test_token_ledgers_racing_cannot_overspend(
        self, model_registry, ability
    ) -> None:
        from zephyrex.extensions.ai.AIQuota import PersistedTokenQuotaLedger

        overall = self._quota(model_registry, ability, user_id=USER, unit_limit=50)
        ledgers = [
            PersistedTokenQuotaLedger(model_registry, USER, ability=ability)
            for _ in range(8)
        ]
        granted: List[int] = []
        start = threading.Barrier(len(ledgers))

        def take(ledger: Any) -> None:
            start.wait()
            try:
                ledger.reserve("m", 10)
                granted.append(10)
            except BaseException:  # noqa: BLE001 - every refusal counts
                pass

        threads = [threading.Thread(target=take, args=(l,)) for l in ledgers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert self._now(model_registry, overall).consumed == sum(granted) <= 50

    @pytest.mark.asyncio
    async def test_guarded_inference_refuses_before_dispatch(
        self, model_registry, ability
    ) -> None:
        from zephyrex.extensions.ai.AIQuota import (
            PersistedTokenQuotaLedger,
            guarded_inference,
        )

        self._quota(model_registry, ability, user_id=USER, unit_limit=10)
        ledger = PersistedTokenQuotaLedger(model_registry, USER, ability=ability)
        called: List[str] = []

        async def inference(prompt: str) -> Dict[str, Any]:
            called.append(prompt)
            return {"usage": {"total_tokens": 1}}

        with pytest.raises(QuotaExhaustedError):
            await guarded_inference(ledger, "m", "x" * 400, inference, max_tokens=50)
        assert called == []
        assert ledger.overall_remaining() == 10


class _SettleFails:
    """A spend cap whose post-call settle fails (the database went away)."""

    limit_usd = Decimal("10")
    period = "month"

    def __init__(self) -> None:
        self.held = Decimal(0)
        self.released = False

    def reserve(self, estimated: Any) -> None:
        self.held = Decimal(str(estimated or 0))

    def settle(self, actual: Any) -> None:
        raise RuntimeError("database gone")

    def release(self) -> None:
        self.released = True


def test_a_failed_settle_keeps_the_answer_and_logs_what_to_reconcile(
    monkeypatch,
) -> None:
    """The paid call has run, so its answer stands; the ERROR names who,
    what and how much, so the charge can be reconciled by hand."""
    from zephyrex.extensions.billing.BLL_CostModel import ConstantCostModel
    from zephyrex.lib.Logging import logger
    from zephyrex.logic.BLL_Providers import RotationManager
    from zephyrex.logic.RotationTestDoubles import fake_rotation_manager

    provider = MagicMock()
    provider.name = "prov-A"
    provider.provider_class = type(
        "P", (), {"cost_model": ConstantCostModel(per_call_usd=Decimal("0.40"))}
    )
    rm = fake_rotation_manager(monkeypatch, [provider])
    cap = _SettleFails()
    monkeypatch.setattr(
        RotationManager, "_persisted_usd_quota", lambda self, ability: cap
    )
    errors: List[str] = []
    sink = logger.add(errors.append, level="ERROR", format="{message}")
    try:
        answer = rm.rotate(
            lambda inst, **kw: "ok", ability="charge.create", model="m-1"
        )
    finally:
        logger.remove(sink)
    assert answer == "ok"
    assert not cap.released
    [line] = [e for e in errors if "settling a call's cost failed" in e]
    for part in (
        "requester=r1",
        "ability=charge.create",
        "provider=prov-A",
        "model=m-1",
        "estimate_usd=0.40",
        "actual_usd=0.40",
    ):
        assert part in line, (part, line)

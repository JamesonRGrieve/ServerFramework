# SPDX-License-Identifier: AGPL-3.0-or-later
"""Token-budget quota guard for AI inference.

Implements the pre-estimate -> reserve -> call -> true-up flow that the
framework's AI provider contract (``zephyrex.extensions.PRV_Abstract_AI``)
declares but leaves unimplemented. It enforces a *nested* budget: one OVERALL
token budget across all models plus optional PER-MODEL budgets. A call is
refused before dispatch (``QuotaExhaustedError``) when its conservative
pre-estimate would exceed EITHER the overall or the model budget; after the
call the ledger reconciles against actual usage, crediting back an
over-estimate and debiting an under-estimate.

``TokenQuotaLedger`` keeps budgets the caller supplies (``None`` =
unlimited) in this process's memory. ``PersistedTokenQuotaLedger`` keeps them
in the quota extension's ``QuotaModel`` rows (ability ``ai_tokens`` overall,
``ai_tokens:<model>`` per model), reserved by one conditional UPDATE each, so
processes with no memory in common share one budget and cannot overspend it.
Both answer the same calls, so ``guarded_inference`` takes either.
"""

from __future__ import annotations

import threading
from typing import Any, Awaitable, Callable, Dict, List, Optional

from zephyrex.extensions.quota.BLL_Quota import QuotaExhaustedError

__all__ = [
    "TokenQuotaLedger",
    "PersistedTokenQuotaLedger",
    "TOKENS_ABILITY",
    "estimate_tokens",
    "true_up_tokens",
    "guarded_inference",
]


class TokenQuotaLedger:
    """A nested token ledger: one overall budget plus optional per-model budgets.

    Thread-safe. A ``None`` budget means "unlimited" for that scope, so a ledger
    with no budgets configured never refuses — enforcement is strictly opt-in.
    """

    def __init__(
        self,
        overall_budget: Optional[int] = None,
        per_model_budgets: Optional[Dict[str, int]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._overall_budget = overall_budget
        self._overall_spent = 0
        self._model_budgets: Dict[str, int] = dict(per_model_budgets or {})
        self._model_spent: Dict[str, int] = {}

    def overall_remaining(self) -> Optional[int]:
        """Tokens left in the overall budget, or ``None`` when unlimited."""
        if self._overall_budget is None:
            return None
        return self._overall_budget - self._overall_spent

    def model_remaining(self, model: str) -> Optional[int]:
        """Tokens left for ``model``, or ``None`` when that model is unlimited."""
        budget = self._model_budgets.get(model)
        if budget is None:
            return None
        return budget - self._model_spent.get(model, 0)

    def reserve(self, model: str, estimate: int) -> None:
        """Pre-decrement the overall and per-model budgets by ``estimate``.

        Refuses the call with :class:`QuotaExhaustedError` when EITHER budget
        would be exceeded — the overall scope is checked first. On refusal no
        budget is spent (the reservation is atomic).
        """
        if estimate < 0:
            raise ValueError("estimate must be non-negative")
        with self._lock:
            overall_rem = self.overall_remaining()
            if overall_rem is not None and estimate > overall_rem:
                raise QuotaExhaustedError(
                    scope="overall", ability="inference", period="token-budget"
                )
            model_rem = self.model_remaining(model)
            if model_rem is not None and estimate > model_rem:
                raise QuotaExhaustedError(
                    scope=f"model:{model}",
                    ability="inference",
                    period="token-budget",
                )
            self._overall_spent += estimate
            self._model_spent[model] = self._model_spent.get(model, 0) + estimate

    def reconcile(self, model: str, estimate: int, actual: int) -> None:
        """Reconcile a prior :meth:`reserve` against the actual token usage.

        ``actual < estimate`` credits the over-estimate back; ``actual >
        estimate`` debits the overage. Spent balances never fall below zero.
        """
        if actual < 0:
            actual = 0
        delta = actual - estimate  # >0: under-estimated (spend more); <0: refund
        with self._lock:
            self._overall_spent = max(0, self._overall_spent + delta)
            self._model_spent[model] = max(0, self._model_spent.get(model, 0) + delta)


TOKENS_ABILITY = "ai_tokens"


class PersistedTokenQuotaLedger(TokenQuotaLedger):
    """A :class:`TokenQuotaLedger` whose budgets are ``QuotaModel`` rows: the
    owner's ``ai_tokens`` rows cap every model, their ``ai_tokens:<model>``
    rows one model. With no row a scope is unlimited, as an unset budget is.
    A reservation takes from the overall and the model rows in one
    transaction, all or none; a budget that cannot be read or written
    raises, so the call does not run."""

    def __init__(
        self,
        model_registry: Any,
        user_id: Optional[str],
        team_id: Optional[str] = None,
        ability: str = TOKENS_ABILITY,
    ) -> None:
        super().__init__()
        self.model_registry = model_registry
        self.user_id = user_id
        self.team_id = team_id
        self.ability = ability

    def _rows(self, ability: str) -> List[Any]:
        from zephyrex.extensions.quota.BLL_QuotaLedger import quotas_for

        return [
            row
            for row in quotas_for(
                self.model_registry, self.user_id, self.team_id, ability
            )
            if row.unit_limit is not None
        ]

    def _model_ability(self, model: str) -> str:
        return f"{self.ability}:{model}"

    @staticmethod
    def _left(rows: List[Any]) -> Optional[int]:
        if not rows:
            return None
        return int(min(row.unit_limit - row.consumed for row in rows))

    def overall_remaining(self) -> Optional[int]:
        return self._left(self._rows(self.ability))

    def model_remaining(self, model: str) -> Optional[int]:
        return self._left(self._rows(self._model_ability(model)))

    def reserve(self, model: str, estimate: int) -> None:
        if estimate < 0:
            raise ValueError("estimate must be non-negative")
        from zephyrex.extensions.quota.BLL_QuotaLedger import consume

        overall = self._rows(self.ability)
        per_model = self._rows(self._model_ability(model))
        overall_ids = {row.id for row in overall}
        # Overall first, as the in-memory ledger checks it first.
        consume(
            self.model_registry,
            [*overall, *per_model],
            amount=estimate,
            scope_of=lambda row: (
                "overall" if row.id in overall_ids else f"model:{model}"
            ),
        )

    def reconcile(self, model: str, estimate: int, actual: int) -> None:
        from zephyrex.extensions.quota.BLL_QuotaLedger import adjust

        delta = max(0, actual) - estimate
        adjust(
            self.model_registry,
            [*self._rows(self.ability), *self._rows(self._model_ability(model))],
            amount=delta,
        )


def estimate_tokens(
    prompt: str,
    max_tokens: Optional[int] = None,
    default_ceiling: int = 4096,
) -> int:
    """Conservative pre-estimate of the tokens a call MAY consume.

    A rough input-token count (~4 chars/token) plus the per-call output ceiling
    (``max_tokens``, or ``default_ceiling`` when unset). Providers with a real
    tokenizer should supply a tighter estimate; this upper bound keeps the
    pre-call quota check safe (never under-reserves).
    """
    input_tokens = max(1, len(prompt) // 4)
    ceiling = max_tokens if max_tokens is not None else default_ceiling
    return input_tokens + max(0, int(ceiling))


def true_up_tokens(response: Any, *, fallback: Optional[int] = None) -> int:
    """Actual tokens consumed, for reconciliation.

    Reads an upstream ``usage`` block when the response carries one: its
    ``total_tokens``, or else the sum of ``input_tokens`` and ``output_tokens``
    (the shape the framework's ``chat_answer`` emits). Otherwise estimates a
    text response by length, or returns ``fallback`` when the shape is unknown
    and a fallback is given.
    """
    if isinstance(response, dict):
        usage = response.get("usage") or {}
        total = usage.get("total_tokens")
        if isinstance(total, (int, float)):
            return int(total)
        counts = [usage.get("input_tokens"), usage.get("output_tokens")]
        parts = [int(count) for count in counts if isinstance(count, (int, float))]
        if parts:
            return sum(parts)
    if isinstance(response, str):
        return max(1, len(response) // 4)
    if fallback is not None:
        return fallback
    return max(1, len(str(response)) // 4)


async def guarded_inference(
    ledger: TokenQuotaLedger,
    model: str,
    prompt: str,
    inference_fn: Callable[..., Awaitable[Any]],
    *,
    max_tokens: Optional[int] = None,
    default_ceiling: int = 4096,
    **inference_kwargs: Any,
) -> Any:
    """Run ``inference_fn(prompt, **inference_kwargs)`` under a nested token budget.

    Pre-estimates the call, reserves against the overall + per-model budgets
    (raising :class:`QuotaExhaustedError` *before* dispatch when either would be
    exceeded), invokes the inference, then reconciles the reservation against the
    actual usage. This is the pre-estimate -> reserve -> call -> true-up flow the
    framework's ``PRV_Abstract_AI`` contract declares; a provider opts in by
    calling it with its own ``inference`` coroutine. A call that raises spends
    nothing: its reservation is released before the error propagates.
    """
    estimate = estimate_tokens(prompt, max_tokens, default_ceiling)
    ledger.reserve(model, estimate)
    actual = 0
    try:
        response = await inference_fn(prompt, **inference_kwargs)
        actual = true_up_tokens(response, fallback=estimate)
    finally:
        ledger.reconcile(model, estimate, actual)
    return response

# SPDX-License-Identifier: AGPL-3.0-or-later
"""embed_or_none: embeddings made for a named user, or none with a warning.

``ai_memories`` called ``EXT_AI.embed`` with no requester, so its tokens
were recorded against nobody and the server's own instance was chosen.
``embed_or_none`` takes the requester (it cannot be left out) and gives a
caller that carries on without embeddings one call to make."""

from typing import Any, List

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai import EXT_AI as module
from zephyrex.extensions.ai.EXT_AI import EXT_AI

# The module, not its class: a Test* name bound here would be collected again.
from zephyrex.extensions.ai import EXT_AI_attribution_test as attribution
from zephyrex.extensions.ai.EXT_AI_attribution_test import usage_rows
from zephyrex.extensions.ExternalErrors import TransientExternalError


class Recorder:
    """The module's logger, its warnings kept (loguru bypasses caplog)."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.warnings: List[str] = []

    def warning(self, message: str, *args: Any, **kwargs: Any) -> None:
        self.warnings.append(message.format(*args))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)


@pytest.fixture
def warnings(monkeypatch) -> List[str]:
    recorder = Recorder(module.logger)
    monkeypatch.setattr(module, "logger", recorder)
    return recorder.warnings


class TestEmbedOrNone(ExtensionServerMixin):
    extension_class = EXT_AI
    openai = attribution.TestAttribution.openai

    async def test_vectors_and_model_recorded_against_the_requester(
        self, openai, admin_a
    ):
        registry, instance = openai
        vectors, model = await EXT_AI.embed_or_none(["a"], admin_a.id)
        assert vectors == [[0.1, 0.2]]
        assert model == "text-embedding-3-small"
        assert usage_rows(registry, instance) == [
            ("input_tokens", 4, admin_a.id),
            ("requests", 1, admin_a.id),
        ]

    @pytest.mark.parametrize(
        "error",
        [
            TransientExternalError("upstream down", provider="openai"),
            HTTPException(status_code=503, detail="no instance can embed"),
        ],
        ids=["provider", "exhausted"],
    )
    async def test_a_failure_is_none_and_one_warning(
        self, admin_a, monkeypatch, warnings, error
    ):
        async def failing(*args: Any, **kwargs: Any) -> Any:
            raise error

        monkeypatch.setattr(EXT_AI, "embed", failing)
        assert await EXT_AI.embed_or_none(["a"], admin_a.id) == (None, None)
        assert len(warnings) == 1
        assert admin_a.id in warnings[0]

    async def test_the_requester_cannot_be_left_out(self):
        with pytest.raises(TypeError):
            await EXT_AI.embed_or_none(["a"])  # type: ignore[call-arg]

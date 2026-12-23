# SPDX-License-Identifier: AGPL-3.0-or-later
"""A Bifrost LLM gateway (https://github.com/maximhq/bifrost): chat,
embeddings and transcription through its OpenAI-compatible API, each model
routed by name (``openai/gpt-5-mini``, ``anthropic/claude-sonnet-4-5``,
``speaches/Systran/faster-whisper-small``).

The operator's instance takes every setting it lacks from the environment,
so a deployment configures it in its env file alone::

    BIFROST_API_URI=http://gateway.internal:8080/v1
    BIFROST_API_KEY=<virtual key>
    BIFROST_MODEL=24gb/qwen3.5-9b:q8
    BIFROST_EXTRA_BODY={"reasoning_effort": "none"}
    BIFROST_TRANSCRIPTION_MODEL=speaches/Systran/faster-whisper-small

A gateway on the private network needs no ``EGRESS_ALLOWED_HOSTS`` line for
the operator's instance (:meth:`OpenAICompatibleProvider.operator_trust`).
An ability whose model is not set leaves the instance unconfigured for it:
rotation moves on rather than asking the gateway for a model named ""."""

from dataclasses import replace
from typing import Any, ClassVar, Dict, Set, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ai.EXT_AI import (
    CHAT,
    EMBEDDINGS,
    EXTRA_BODY_SETTING,
    EXTRA_HEADERS_SETTING,
    TIMED_TRANSCRIPTION,
    TRANSCRIPTION,
)
from zephyrex.extensions.ai.OpenAICompatible import OpenAICompatibleProvider
from zephyrex.logic.BLL_Providers import ProviderInstanceModel


class PRV_Bifrost_AI(OpenAICompatibleProvider):
    name: ClassVar[str] = "bifrost"
    friendly_name: ClassVar[str] = "Bifrost"
    description: ClassVar[str] = "A Bifrost LLM gateway"
    _abilities: ClassVar[Set[str]] = {
        CHAT,
        EMBEDDINGS,
        TRANSCRIPTION,
        TIMED_TRANSCRIPTION,
    }
    _env: ClassVar[Dict[str, Any]] = {"BIFROST_API_URI": "", "BIFROST_API_KEY": ""}
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        InstanceSetting(
            "base_url", "Gateway address, ending /v1", env="BIFROST_API_URI"
        ),
        InstanceSetting.api_key(
            "Virtual key, if the gateway wants one", env="BIFROST_API_KEY"
        ),
        InstanceSetting(
            "model",
            "Model, as provider/model",
            field="model_name",
            env="BIFROST_MODEL",
            optional=True,
        ),
        InstanceSetting(
            "embedding_model",
            "Embedding model, as provider/model",
            env="BIFROST_EMBEDDING_MODEL",
            optional=True,
        ),
        InstanceSetting(
            "transcription_model",
            "Transcription model, as provider/model",
            env="BIFROST_TRANSCRIPTION_MODEL",
            optional=True,
        ),
        InstanceSetting(
            "timed_transcription_model",
            "Transcription model for captions (answers verbose_json with "
            "segments); else the transcription model",
            env="BIFROST_TIMED_TRANSCRIPTION_MODEL",
            optional=True,
        ),
        replace(EXTRA_BODY_SETTING, env="BIFROST_EXTRA_BODY", optional=True),
        replace(EXTRA_HEADERS_SETTING, env="BIFROST_EXTRA_HEADERS", optional=True),
    )

    @classmethod
    async def transcribe(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
    ) -> dict[str, Any]:
        cls.required(instance, "transcription_model")
        return await super().transcribe(instance, audio, filename, language)

    @classmethod
    async def transcribe_timed(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: str | None,
    ) -> dict[str, Any]:
        if not (cls.setting(instance, "timed_transcription_model") or "").strip():
            cls.required(instance, "transcription_model")
        return await super().transcribe_timed(instance, audio, filename, language)

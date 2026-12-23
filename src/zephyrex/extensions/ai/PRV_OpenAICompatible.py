# SPDX-License-Identifier: AGPL-3.0-or-later
"""Any server that speaks the OpenAI API (Ollama, vLLM, LM Studio,
llama.cpp's server, LiteLLM): chat, text completion and embeddings at ``base_url`` (such as
``http://192.168.1.20:11434/v1``), with an optional key. The operator's
(root or system) instance reaches a server on the private network as it
is; a user's or team's instance reaches one only if ``EGRESS_ALLOWED_HOSTS``
names it."""

from typing import Any, ClassVar, Dict, Set, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ai.EXT_AI import (
    CHAT,
    EMBEDDINGS,
    EXTRA_BODY_SETTING,
    EXTRA_HEADERS_SETTING,
    TEXT_COMPLETION,
    TOKEN_COUNT,
)
from zephyrex.extensions.ai.OpenAICompatible import OpenAICompatibleProvider


class PRV_OpenAICompatible_AI(OpenAICompatibleProvider):
    name: ClassVar[str] = "openai_compatible"
    friendly_name: ClassVar[str] = "OpenAI-compatible server"
    description: ClassVar[str] = "A model server that speaks the OpenAI API"
    _abilities: ClassVar[Set[str]] = {CHAT, EMBEDDINGS, TEXT_COMPLETION, TOKEN_COUNT}
    _env: ClassVar[Dict[str, Any]] = {}
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        InstanceSetting("base_url", "API address, ending /v1"),
        InstanceSetting.api_key("API key, if any"),
        InstanceSetting("model", "Chat model", field="model_name"),
        InstanceSetting("embedding_model", "Embedding model"),
        EXTRA_BODY_SETTING,
        EXTRA_HEADERS_SETTING,
    )

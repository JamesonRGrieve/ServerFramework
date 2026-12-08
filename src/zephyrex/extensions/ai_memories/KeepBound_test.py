# SPDX-License-Identifier: AGPL-3.0-or-later
"""A memory past its bound is refused before it is embedded.

``keep`` asked the embedding model about any content and only then let
the model's ``max_length`` refuse it: an oversize memory cost an embedding
call (a paid one on a hosted model) and still failed. The length is now
checked first."""

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_memories import BLL_AI_Memories
from zephyrex.extensions.ai_memories.BLL_AI_Memories import (
    MAX_MEMORY_CHARACTERS,
    MemoryManager,
)
from zephyrex.extensions.ai_memories.EXT_AI_Memories import EXT_AI_Memories


class TestKeepBound(ExtensionServerMixin):
    extension_class = EXT_AI_Memories

    async def test_an_oversize_memory_is_never_embedded(
        self, admin_a, model_registry, monkeypatch
    ):
        asked = []

        async def embedding_of(content, requester_id):
            asked.append(content)
            return None, None

        monkeypatch.setattr(BLL_AI_Memories, "embedding_of", embedding_of)
        memories = MemoryManager(requester_id=admin_a.id, model_registry=model_registry)
        with pytest.raises(HTTPException) as refused:
            await memories.keep("agent", "x" * (MAX_MEMORY_CHARACTERS + 1))
        assert refused.value.status_code == 422
        assert asked == []
        kept = await memories.keep("agent", "fits")
        assert kept.content == "fits" and asked == ["fits"]

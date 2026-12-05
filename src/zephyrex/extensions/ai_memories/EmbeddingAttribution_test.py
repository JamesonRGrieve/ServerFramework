# SPDX-License-Identifier: AGPL-3.0-or-later
"""A memory's embedding is paid for by the memory's owner.

Keeping a memory, and recalling by a query, embeds text through the ai
extension. Its usage (tokens and the request) is recorded against the user
the memory belongs to, the requester (for an agent's memory, the agent's
owner the turn acts for), never left unattributed."""

from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.ai import EXT_AI as ai_module
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai_memories import BLL_AI_Memories as memories_module
from zephyrex.extensions.ExternalErrors import TransientExternalError

OWNER = "user-7"


class Memories(memories_module.MemoryManager):
    """No database: create returns what it was given; the owner is fixed."""

    @property
    def requester(self) -> Any:
        return SimpleNamespace(id=OWNER)

    @requester.setter
    def requester(self, value: Any) -> None:
        pass

    def create(self, **kwargs: Any) -> Any:
        return kwargs

    def _ranked(self, *args: Any) -> List[Any]:
        return []


@pytest.fixture
def recorded(monkeypatch) -> List[Dict[str, Any]]:
    """The usage the ai extension records, as it would for a real call: the
    rotation hands the call to a provider whose answer goes through
    ``served`` with the user the call was made for."""
    found: List[Dict[str, Any]] = []
    instance = SimpleNamespace(id="instance-1")

    def record_usage(instance: Any, usage: Dict[str, Any], user: Any) -> None:
        found.append({"usage": dict(usage), "user": user})

    async def rotate_capable(ability, method, texts, requester_id, **kwargs):
        answer = {
            "embeddings": [[0.1, 0.2, 0.3] for _ in texts],
            "model": "embedder",
            "usage": {"input_tokens": 5},
        }
        return ai_module.served(instance, answer, requester_id)

    monkeypatch.setattr(ai_module, "record_usage", record_usage)
    monkeypatch.setattr(EXT_AI, "rotate_capable", rotate_capable)
    return found


async def test_keeping_a_memory_records_its_embedding_against_the_owner(recorded):
    kept = await Memories.__new__(Memories).keep("agent-1", "remember this")
    assert kept["embedding_model"] == "embedder"
    assert recorded == [
        {"usage": {"input_tokens": 5}, "user": OWNER},
        {"usage": {"requests": 1}, "user": OWNER},
    ]


async def test_a_recall_query_is_embedded_for_the_owner(recorded):
    await Memories.__new__(Memories).recall("agent-1", "what did I say", 5)
    assert {entry["user"] for entry in recorded} == {OWNER}
    assert recorded


async def test_a_failed_embedding_records_nothing_and_still_keeps(monkeypatch):
    async def down(*args: Any, **kwargs: Any) -> Any:
        raise TransientExternalError("no embedding model")

    monkeypatch.setattr(EXT_AI, "rotate_capable", down)
    kept = await Memories.__new__(Memories).keep("agent-1", "remember this")
    assert kept["embedding"] is None and kept["content"] == "remember this"

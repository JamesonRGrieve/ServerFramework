# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recall decodes a memory's embedding once, not on every recall.

The decoded vectors are kept as float32 arrays, bounded (least recently
used out) by AI_MEMORIES_EMBEDDING_CACHE_BYTES, and dropped by every write
to the memory: its create, update and delete. An entry is also tagged with
the memory's model and last update, so a change made elsewhere (another
worker) is decoded again rather than served stale."""

import json
from types import SimpleNamespace
from typing import Any, List

import numpy as np
import pytest

from zephyrex.extensions.ai_memories import BLL_AI_Memories as memories_module
from zephyrex.extensions.ai_memories.BLL_AI_Memories import (
    DEFAULT_EMBEDDING_CACHE_BYTES,
    EMBEDDING_CACHE_SETTING,
    EmbeddingCache,
    MemoryManager,
    similarities,
)
from zephyrex.extensions.ai_memories.EXT_AI_Memories import EXT_AI_Memories
from zephyrex.logic.AbstractLogicManager import AbstractBLLManager

FLOAT32 = 4


def memory(id: str, vector: List[float], model: str = "m", updated: str = "t1"):
    return SimpleNamespace(
        id=id,
        content=f"memory {id}",
        key=None,
        embedding=json.dumps(vector),
        embedding_model=model,
        updated_at=updated,
        created_at="2026-10-01",
    )


@pytest.fixture
def cache(monkeypatch) -> EmbeddingCache:
    fresh = EmbeddingCache()
    monkeypatch.setattr(memories_module, "EMBEDDINGS", fresh)
    return fresh


def bound(monkeypatch, size: int) -> None:
    """The setting read as ``size`` (env reads app settings before the
    process environment, so the reader is stubbed, not the variable)."""
    monkeypatch.setattr(memories_module, "env_int", lambda name, default: size)


def test_the_setting_is_declared_with_its_default(monkeypatch):
    assert EXT_AI_Memories._env[EMBEDDING_CACHE_SETTING] == str(
        DEFAULT_EMBEDDING_CACHE_BYTES
    )
    asked = []
    monkeypatch.setattr(
        memories_module,
        "env_int",
        lambda name, default: asked.append((name, default)) or default,
    )
    assert EmbeddingCache.max_bytes() == DEFAULT_EMBEDDING_CACHE_BYTES
    assert asked == [(EMBEDDING_CACHE_SETTING, DEFAULT_EMBEDDING_CACHE_BYTES)]


def test_a_vector_is_decoded_once_as_compact_float32(cache, monkeypatch):
    decodes = []
    real = memories_module._decoded
    monkeypatch.setattr(
        memories_module, "_decoded", lambda text: decodes.append(1) or real(text)
    )
    kept = memory("a", [0.5, -0.25, 1.0])
    first = cache.vector(kept)
    assert cache.vector(kept) is first and len(decodes) == 1
    assert first.dtype == np.float32 and first.nbytes == 3 * FLOAT32
    assert first.tolist() == [0.5, -0.25, 1.0]
    assert not first.flags.writeable, "a shared vector is read-only"
    assert cache.size_bytes == 3 * FLOAT32 and len(cache) == 1


def test_a_changed_memory_is_decoded_again(cache):
    first = cache.vector(memory("a", [1.0, 0.0]))
    changed = cache.vector(memory("a", [0.0, 1.0], updated="t2"))
    assert changed.tolist() == [0.0, 1.0] and changed is not first
    other_model = cache.vector(memory("a", [0.5, 0.5], model="m2", updated="t2"))
    assert other_model.tolist() == [0.5, 0.5]
    assert len(cache) == 1 and cache.size_bytes == 2 * FLOAT32


def test_the_least_recently_used_go_first_past_the_bound(cache, monkeypatch):
    bound(monkeypatch, 2 * 4 * FLOAT32)  # room for two 4-float vectors
    a, b, c = (memory(n, [1.0, 2.0, 3.0, 4.0]) for n in "abc")
    cache.vector(a)
    cache.vector(b)
    cache.vector(a)  # a is now the most recently used
    cache.vector(c)
    assert len(cache) == 2 and cache.size_bytes == 2 * 4 * FLOAT32
    assert cache.vector(a) is cache.vector(a)  # still kept
    assert "b" not in cache._entries


def test_a_lowered_bound_applies_at_the_next_decode(cache, monkeypatch):
    for name in "abcd":
        cache.vector(memory(name, [1.0, 2.0]))
    bound(monkeypatch, 2 * FLOAT32)
    cache.vector(memory("e", [1.0, 2.0]))
    assert len(cache) == 1 and cache.size_bytes == 2 * FLOAT32


@pytest.mark.parametrize("size", [0, -5])
def test_a_bound_of_zero_keeps_nothing(cache, monkeypatch, size):
    bound(monkeypatch, size)
    assert cache.vector(memory("a", [1.0])).tolist() == [1.0]
    assert len(cache) == 0 and cache.size_bytes == 0


def test_a_vector_larger_than_the_bound_is_not_kept(cache, monkeypatch):
    bound(monkeypatch, 3 * FLOAT32)
    assert cache.vector(memory("big", [1.0] * 4)).tolist() == [1.0] * 4
    assert len(cache) == 0


def test_a_memory_not_stored_is_decoded_but_not_kept(cache):
    loose = SimpleNamespace(embedding=json.dumps([1.0, 2.0]), embedding_model="m")
    assert cache.vector(loose).tolist() == [1.0, 2.0]
    assert len(cache) == 0


def test_similarities_match_the_plain_cosine(cache):
    generator = np.random.default_rng(1996)
    rows = generator.uniform(-1, 1, size=(50, 64)).tolist()
    found = [memory(f"m{i}", row) for i, row in enumerate(rows)]
    query = generator.uniform(-1, 1, size=64).tolist()
    for _ in range(2):  # cold, then from the cache
        scores = similarities(found, query, "m")
        for index, row in enumerate(rows):
            plain = np.dot(row, query) / (np.linalg.norm(row) * np.linalg.norm(query))
            assert scores[index] == pytest.approx(plain, abs=1e-6)
    assert len(cache) == 50


class TestEveryWriteDropsTheEntry:
    """create, update and delete (batch ones go through these) drop the
    memory's decoded vector, whether or not the write succeeds."""

    class Memories(MemoryManager):
        @property
        def requester(self) -> Any:
            return SimpleNamespace(id="user-1")

        @requester.setter
        def requester(self, value: Any) -> None:
            pass

    @pytest.fixture
    def manager(self, monkeypatch):
        written = SimpleNamespace(id="a", embedding_model="m")
        monkeypatch.setattr(
            AbstractBLLManager, "create", lambda self, **kwargs: written
        )
        monkeypatch.setattr(
            AbstractBLLManager, "update", lambda self, id, **kwargs: written
        )
        monkeypatch.setattr(AbstractBLLManager, "delete", lambda self, id: None)
        return self.Memories.__new__(self.Memories)

    def test_create(self, cache, manager):
        cache.vector(memory("a", [1.0]))
        manager.create(agent_id="agent-1", content="x")
        assert len(cache) == 0

    def test_update(self, cache, manager):
        cache.vector(memory("a", [1.0]))
        manager.update("a", key="label")
        assert len(cache) == 0

    def test_delete(self, cache, manager):
        cache.vector(memory("a", [1.0]))
        manager.delete("a")
        assert len(cache) == 0

    def test_a_failed_write_still_drops_it(self, cache, manager, monkeypatch):
        def refused(self, id, **kwargs):
            raise RuntimeError("refused")

        monkeypatch.setattr(AbstractBLLManager, "update", refused)
        cache.vector(memory("a", [1.0]))
        with pytest.raises(RuntimeError):
            manager.update("a", key="label")
        assert len(cache) == 0

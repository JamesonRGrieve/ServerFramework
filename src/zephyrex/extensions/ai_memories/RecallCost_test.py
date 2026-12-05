# SPDX-License-Identifier: AGPL-3.0-or-later
"""Recall reads only memories that could rank, and ranks them off the event
loop, with the same answers as before.

Recall used to read the agent's 2,000 most recent memories (content and
embedding JSON each), then score them with a pure-Python cosine, all on the
event loop. Characterization first (which memories come back, in which
order), then the cost: the read, the thread, and a 2,000 x 1,536 ranking
whose time ``--durations`` reports."""

import asyncio
import json
import random
import threading
from types import SimpleNamespace
from typing import List, Optional, Tuple

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.ai_memories import BLL_AI_Memories as memories_module
from zephyrex.extensions.ai_memories.BLL_AI_Memories import (
    MIN_SIMILARITY,
    MemoryManager,
    rank,
    words,
)
from zephyrex.extensions.ai_memories.EXT_AI_Memories import EXT_AI_Memories
from zephyrex.pydantic2.registry import ModelRegistry

MODEL = "embed-fixed"
# Fixed embeddings by text, as an embedding model would answer.
VECTORS = {
    "the user prefers tea": [0.9, 0.1, 0.0],
    "the server room is cold": [0.0, 0.2, 0.9],
    "they drink oolong daily": [0.8, 0.3, 0.1],
    "what does the user drink?": [1.0, 0.2, 0.0],
}


def fixed_embedding(text: str) -> Tuple[Optional[List[float]], Optional[str]]:
    vector = VECTORS.get(text)
    return (vector, MODEL) if vector else (None, None)


class TestRecallCost(ExtensionServerMixin):
    extension_class = EXT_AI_Memories

    @pytest.fixture(scope="module")
    def extension_app(self, server):
        return server.app

    @pytest.fixture(autouse=True)
    def attached(self, server, monkeypatch, rotation_over) -> None:
        registry = server.app.state.model_registry
        monkeypatch.setattr(
            ModelRegistry, "attached", classmethod(lambda cls: registry)
        )
        monkeypatch.setattr(EXT_AI, "_root_rotation_cache", rotation_over())

    @pytest.fixture
    def embedded(self, monkeypatch):
        async def embedding_of(text, requester_id=None):
            return fixed_embedding(text)

        monkeypatch.setattr(memories_module, "embedding_of", embedding_of)

    @pytest.fixture
    def reads(self, monkeypatch):
        """How many memories each of the manager's list calls returned."""
        counted: List[int] = []
        real = MemoryManager.list

        def list_(self, *args, **kwargs):
            rows = real(self, *args, **kwargs)
            counted.append(len(rows))
            return rows

        monkeypatch.setattr(MemoryManager, "list", list_)
        return counted

    async def _keep(self, admin, agent, *contents, key=None):
        kept = []
        for content in contents:
            kept.append(
                await EXT_AI_Memories.keep_memory(admin.id, agent, content, key=key)
            )
        return kept

    async def _recall(self, admin, agent, query, limit=5):
        found = await EXT_AI_Memories.recall_memories(admin.id, agent, query, limit)
        return [m["content"] for m in found]

    # Characterization: the answers stay.

    async def test_words_rank_by_share_then_newest(self, admin_a):
        agent = "recall-words"
        await self._keep(
            admin_a,
            agent,
            "deploy at nine",
            "the deploy key rotates monthly",
            "lunch is at noon",
            "rotate the key",
        )
        assert await self._recall(admin_a, agent, "deploy key") == [
            "the deploy key rotates monthly",
            "rotate the key",
            "deploy at nine",
        ]

    async def test_a_key_label_counts_as_words(self, admin_a):
        agent = "recall-label"
        await self._keep(admin_a, agent, "rotates monthly", key="vault")
        await self._keep(admin_a, agent, "nothing related")
        assert await self._recall(admin_a, agent, "vault") == ["rotates monthly"]

    async def test_words_outside_ascii_still_match(self, admin_a):
        agent = "recall-unicode"
        await self._keep(admin_a, agent, "Élan vital is the theme", "unrelated")
        assert await self._recall(admin_a, agent, "élan") == ["Élan vital is the theme"]

    async def test_a_substring_is_not_a_word(self, admin_a):
        agent = "recall-substring"
        await self._keep(admin_a, agent, "deployment notes", "deploy notes")
        assert await self._recall(admin_a, agent, "deploy") == ["deploy notes"]

    async def test_a_long_query_still_ranks_by_words(self, admin_a):
        agent = "recall-long"
        await self._keep(admin_a, agent, "alpha", "omega")
        query = " ".join(f"w{i}" for i in range(40)) + " omega"
        assert await self._recall(admin_a, agent, query) == ["omega"]

    async def test_meaning_outranks_words(self, admin_a, embedded):
        agent = "recall-meaning"
        await self._keep(
            admin_a,
            agent,
            "the user prefers tea",
            "the server room is cold",
            "they drink oolong daily",
        )
        assert await self._recall(admin_a, agent, "what does the user drink?") == [
            "the user prefers tea",
            "they drink oolong daily",
            # Not similar, but it shares "the" with the query.
            "the server room is cold",
        ]

    async def test_nothing_related_is_nothing(self, admin_a):
        agent = "recall-none"
        await self._keep(admin_a, agent, "lunch is at noon")
        assert await self._recall(admin_a, agent, "deploy") == []

    # The cost.

    async def test_only_memories_that_could_rank_are_read(self, admin_a, reads):
        agent = "recall-read"
        await self._keep(admin_a, agent, *[f"filler {i}" for i in range(30)])
        await self._keep(admin_a, agent, "the deploy key")
        reads.clear()
        assert await self._recall(admin_a, agent, "deploy") == ["the deploy key"]
        assert reads and max(reads) == 1

    async def test_ranking_runs_off_the_event_loop(self, admin_a, monkeypatch):
        agent = "recall-thread"
        await self._keep(admin_a, agent, "the deploy key")
        loop_thread = threading.get_ident()
        ranked_on = []
        real = memories_module.rank

        def spy(*args, **kwargs):
            ranked_on.append(threading.get_ident())
            return real(*args, **kwargs)

        monkeypatch.setattr(memories_module, "rank", spy)
        assert await self._recall(admin_a, agent, "deploy") == ["the deploy key"]
        assert ranked_on and loop_thread not in ranked_on

    async def test_the_loop_stays_free_while_recall_ranks(self, admin_a, monkeypatch):
        """A slow ranking does not hold up other tasks on the loop."""
        agent = "recall-free"
        await self._keep(admin_a, agent, "the deploy key")
        started, release = threading.Event(), threading.Event()
        released_in_time = []
        real = memories_module.rank

        def slow(*args, **kwargs):
            started.set()
            # On the loop this blocks the very task that would release it.
            released_in_time.append(release.wait(5))
            return real(*args, **kwargs)

        monkeypatch.setattr(memories_module, "rank", slow)
        recall = asyncio.ensure_future(self._recall(admin_a, agent, "deploy"))
        while not started.is_set():
            await asyncio.sleep(0.01)
        ticked = await asyncio.wait_for(asyncio.sleep(0, result="ticked"), 1)
        release.set()
        assert ticked == "ticked"
        assert await recall == ["the deploy key"]
        assert released_in_time == [True]


def _benchmark_memories(count: int, dimensions: int):
    generator = random.Random(1996)
    found = []
    for index in range(count):
        vector = [generator.uniform(-1, 1) for _ in range(dimensions)]
        found.append(
            SimpleNamespace(
                id=f"memory-{index}",
                content=f"memory {index} about topic {index % 17}",
                key=None,
                embedding=json.dumps(vector),
                embedding_model=MODEL,
                created_at=f"2026-10-01T00:{index // 60:02d}:{index % 60:02d}",
            )
        )
    query = [generator.uniform(-1, 1) for _ in range(dimensions)]
    return found, query


def test_rank_2000_memories_of_1536_dimensions():
    """The benchmark (its time is the test's, in ``--durations``), checked
    against the plain cosine so the speed changes no answer. The query is
    one memory's own embedding, so similarity ranks as well as words."""
    found, _ = _benchmark_memories(2000, 1536)
    query = json.loads(found[1000].embedding)
    terms = set(words("topic 3"))

    def expected_score(memory):
        similarity = memories_module.cosine(query, json.loads(memory.embedding))
        overlap = len(terms & set(words(memory.content))) / len(terms)
        return (similarity if similarity >= MIN_SIMILARITY else 0.0, overlap)

    scored = [(expected_score(m), m) for m in found]
    related = [(s, m) for s, m in scored if s[0] > 0 or s[1] > 0]
    related.sort(key=lambda pair: (pair[0], str(pair[1].created_at)), reverse=True)
    wanted = [m.content for _, m in related[:50]]
    ranked = rank(found, "topic 3", query, MODEL, 50)
    assert [m.content for m in ranked] == wanted
    assert ranked[0] is found[1000]

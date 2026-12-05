# SPDX-License-Identifier: AGPL-3.0-or-later
"""Long-term memories: what an agent (or a user's tooling) keeps beyond a
single turn, in the app's own database.

A memory belongs to the user it was kept for (its owner, who sees it
through the REST routes and the abilities) and names the agent it is
about. Its embedding, when an embedding model is configured in the ai
extension, lets recall rank by meaning; without one, recall matches words.
Embeddings are stored with the model that made them, and only compared
with embeddings from the same model.
"""

import asyncio
import json
import math
import threading
from collections import OrderedDict
from typing import Any, ClassVar, Dict, Hashable, List, Optional, Sequence, Tuple

import numpy as np
from sqlalchemy import or_

from pydantic import BaseModel as RouteModel
from pydantic import Field

from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.lib.Environment import env_int
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.logic.AbstractLogicManager import (
    AbstractBLLManager,
    ApplicationModel,
    ModelMeta,
    StringSearchModel,
    UpdateMixinModel,
)
from zephyrex.logic.AbstractLogicManager.ownership import (
    created_records,
    each_created,
    owned_by,
)
from zephyrex.logic.BLL_Auth import TeamModel, UserModel
from zephyrex.pydantic2.fastapi import AuthType, RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.pydantic2.registry import BaseModel

MAX_MEMORY_CHARACTERS = 20_000
MAX_RECALL = 50
# How many of an agent's most recent memories recall ranks.
RECALL_CANDIDATES = 2_000
# Below this cosine similarity a memory is not considered related.
MIN_SIMILARITY = 0.2
# A query of more words than this ranks the most recent candidates without
# narrowing them by its words first (a query is not a thousand-way OR).
MAX_FILTER_TERMS = 32
# Decoded embeddings kept between recalls, in bytes (0 turns the cache off).
EMBEDDING_CACHE_SETTING = "AI_MEMORIES_EMBEDDING_CACHE_BYTES"
DEFAULT_EMBEDDING_CACHE_BYTES = 64 * 1024 * 1024


class EmbeddingCache:
    """Memories' embeddings decoded from their JSON text, by memory id, as
    float32 arrays (a list of floats would cost about eight times more),
    least recently used first out once they pass ``max_bytes``.

    Each entry is tagged with the memory's embedding model and last update,
    so one changed in another process (or another worker) is decoded again
    rather than served stale; the managers' writes also drop the entry
    they change. Thread-safe: recalls rank on worker threads."""

    def __init__(self) -> None:
        self._entries: "OrderedDict[str, Tuple[Hashable, np.ndarray]]" = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    @staticmethod
    def max_bytes() -> int:
        return max(0, env_int(EMBEDDING_CACHE_SETTING, DEFAULT_EMBEDDING_CACHE_BYTES))

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def __len__(self) -> int:
        return len(self._entries)

    def vector(self, memory: Any) -> np.ndarray:
        """``memory``'s embedding (it has one), decoded once. A memory
        with no id (not stored) is decoded and not kept."""
        if getattr(memory, "id", None) is None:
            return _decoded(memory.embedding)
        key = str(memory.id)
        tag = (memory.embedding_model, str(getattr(memory, "updated_at", None)))
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit[0] == tag:
                self._entries.move_to_end(key)
                return hit[1]
        vector = _decoded(memory.embedding)
        limit = self.max_bytes()
        with self._lock:
            self._drop(key)
            if vector.nbytes <= limit:
                self._entries[key] = (tag, vector)
                self._bytes += vector.nbytes
            # A lowered bound applies at the next decode.
            while self._bytes > limit:
                _, (_, oldest) = self._entries.popitem(last=False)
                self._bytes -= oldest.nbytes
        return vector

    def forget(self, memory_id: Any) -> None:
        with self._lock:
            self._drop(str(memory_id))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0

    def _drop(self, key: str) -> None:
        found = self._entries.pop(key, None)
        if found is not None:
            self._bytes -= found[1].nbytes


def _decoded(embedding: str) -> np.ndarray:
    vector = np.asarray(json.loads(embedding), dtype=np.float32)
    vector.setflags(write=False)
    return vector


EMBEDDINGS = EmbeddingCache()


async def embedding_of(
    text: str, requester_id: Optional[str]
) -> Tuple[Optional[List[float]], Optional[str]]:
    """``text``'s embedding and the model that made it, from the ai
    extension, its usage recorded against ``requester_id`` (the memory's
    owner); ``(None, None)`` when no embedding model is configured or the
    call fails (the memory is still kept, and recalled by its words)."""
    from fastapi import HTTPException

    from zephyrex.extensions.ai.EXT_AI import EXT_AI
    from zephyrex.extensions.ExternalErrors import BaseExternalError

    try:
        found = await EXT_AI.embed([text], requester_id=requester_id)
    except (HTTPException, BaseExternalError) as exc:
        logger.warning("Memory kept without an embedding: %s", exc)
        return None, None
    embeddings = found.get("embeddings") or []
    return (embeddings[0] if embeddings else None), found.get("model")


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def words(text: str) -> List[str]:
    return [
        w for w in "".join(c.lower() if c.isalnum() else " " for c in text).split() if w
    ]


def similarities(
    memories: List[Any],
    query_embedding: Optional[List[float]],
    embedding_model: Optional[str],
) -> Dict[int, float]:
    """Each memory's cosine similarity to the query, by its index: those
    with an embedding from the same model and of the query's length, at
    once as one matrix product."""
    if not query_embedding:
        return {}
    indexes, rows = [], []
    for index, memory in enumerate(memories):
        if memory.embedding and memory.embedding_model == embedding_model:
            vector = EMBEDDINGS.vector(memory)
            if len(vector) == len(query_embedding):
                indexes.append(index)
                rows.append(vector)
    if not rows:
        return {}
    matrix = np.stack(rows).astype(np.float64)
    query = np.asarray(query_embedding, dtype=np.float64)
    norms = np.linalg.norm(matrix, axis=1) * np.linalg.norm(query)
    dots = matrix @ query
    scores = np.divide(dots, norms, out=np.zeros_like(dots), where=norms != 0)
    return dict(zip(indexes, scores.tolist()))


def rank(
    memories: List[Any],
    query: str,
    query_embedding: Optional[List[float]],
    embedding_model: Optional[str],
    limit: int,
) -> List[Any]:
    """The ``limit`` memories most related to ``query``: by embedding
    similarity where both sides have one from the same model, then by the
    share of the query's words they contain; newest first among equals.
    CPU work: the async caller runs it off the event loop."""
    terms = set(words(query))
    similar = similarities(memories, query_embedding, embedding_model)

    def score(index: int, memory: Any) -> tuple:
        similarity = similar.get(index, 0.0)
        present = set(words(f"{memory.key or ''} {memory.content}"))
        overlap = len(terms & present) / len(terms) if terms else 0.0
        return (similarity if similarity >= MIN_SIMILARITY else 0.0, overlap)

    scored = [(score(i, m), m) for i, m in enumerate(memories)]
    related = [(s, m) for s, m in scored if s[0] > 0 or s[1] > 0]
    related.sort(key=lambda pair: (pair[0], str(pair[1].created_at)), reverse=True)
    return [m for _, m in related[:limit]]


class MemoryModel(
    ApplicationModel,
    UpdateMixinModel,
    UserModel.Reference.Optional,
    TeamModel.Reference.ID.Optional,
    metaclass=ModelMeta,
):
    agent_id: str = Field(..., description="The agent the memory is about")
    conversation_id: Optional[str] = Field(
        None, description="The conversation it came from, if any"
    )
    key: Optional[str] = Field(None, description="A short label for the memory")
    content: str = Field(
        ..., description="What is remembered", max_length=MAX_MEMORY_CHARACTERS
    )
    source: str = Field("agent", description="Where it came from (agent, user, import)")
    embedding: Optional[str] = Field(
        None, description="Set by the server: the embedding, as a JSON array"
    )
    embedding_model: Optional[str] = Field(
        None, description="Set by the server: the model that made the embedding"
    )

    table_comment: ClassVar[str] = (
        "Long-term memories an agent keeps for its user, with embeddings for recall"
    )

    class Create(
        BaseModel, UserModel.Reference.ID.Optional, TeamModel.Reference.ID.Optional
    ):
        agent_id: str
        conversation_id: Optional[str] = None
        key: Optional[str] = None
        content: str = Field(..., max_length=MAX_MEMORY_CHARACTERS)
        source: str = "agent"
        embedding: Optional[str] = None
        embedding_model: Optional[str] = None

    class Update(BaseModel):
        key: Optional[str] = None

    class Search(
        ApplicationModel.Search,
        UpdateMixinModel.Search,
        UserModel.Reference.ID.Search,
    ):
        agent_id: Optional[StringSearchModel] = None
        conversation_id: Optional[StringSearchModel] = None
        key: Optional[StringSearchModel] = None
        content: Optional[StringSearchModel] = None
        source: Optional[StringSearchModel] = None


class RememberRequest(RouteModel):
    agent_id: str
    content: str = Field(..., max_length=MAX_MEMORY_CHARACTERS)
    key: Optional[str] = None
    conversation_id: Optional[str] = None


class RecallRequest(RouteModel):
    agent_id: str
    query: str
    limit: int = Field(5, ge=1, le=MAX_RECALL)


class RecalledMemories(RouteModel):
    memories: List[MemoryModel]


class MemoryManager(AbstractBLLManager, RouterMixin):
    """Memories are kept through :meth:`keep` (which the remember route and
    the abilities use, embedding first); the generic routes read, search and
    delete them."""

    _model = MemoryModel

    prefix: ClassVar[Optional[str]] = "/v1/memory"
    tags: ClassVar[Optional[List[str]]] = ["Memories"]
    auth_type: ClassVar[AuthType] = AuthType.JWT
    routes_to_register: ClassVar[List[RouteType]] = [
        RouteType.GET,
        RouteType.LIST,
        RouteType.SEARCH,
        RouteType.DELETE,
    ]

    def create(self, **kwargs: Any) -> Any:
        """Memories kept for the requester (ROOT and SYSTEM name the owner)."""
        created = super().create(**each_created(kwargs, owned_by(self.requester.id)))
        for memory in created_records(created):
            EMBEDDINGS.forget(memory.id)
        return created

    def update(self, id: str, **kwargs: Any) -> Any:
        """Only a memory's label changes; what is remembered does not."""
        try:
            return super().update(id, **{k: v for k, v in kwargs.items() if k == "key"})
        finally:
            EMBEDDINGS.forget(id)

    def delete(self, id: str) -> None:
        try:
            super().delete(id)
        finally:
            EMBEDDINGS.forget(id)

    async def keep(
        self,
        agent_id: str,
        content: str,
        key: Optional[str] = None,
        conversation_id: Optional[str] = None,
        source: str = "agent",
    ) -> Any:
        """Embed ``content`` (when a model is configured) and keep it."""
        vector, model = await embedding_of(content, self.requester.id)
        return await call_off_loop(
            self.create,
            agent_id=agent_id,
            content=content,
            key=key,
            conversation_id=conversation_id,
            source=source,
            embedding=json.dumps(vector) if vector else None,
            embedding_model=model,
        )

    def recent(self, agent_id: str, limit: int) -> List[Any]:
        result: List[Any] = self.list(
            agent_id=agent_id, sort_by="created_at", sort_order="desc", limit=limit
        )
        return result

    def candidates(
        self,
        agent_id: str,
        terms: List[str],
        by_embedding: bool,
        embedding_model: Optional[str],
    ) -> List[Any]:
        """The most recent memories that could rank: (``by_embedding``)
        those with an embedding from ``embedding_model``, or holding one of ``terms`` (in
        the query, a superset of :func:`words`' match). Every recent memory
        when the terms can't be put to the database: too many of them, or
        not ASCII (SQLite folds only ASCII case)."""
        if len(terms) > MAX_FILTER_TERMS or not all(t.isascii() for t in terms):
            return self.recent(agent_id, RECALL_CANDIDATES)
        could_rank = [
            column.ilike(f"%{term}%")
            for term in terms
            for column in (self.DB.content, self.DB.key)
        ]
        if by_embedding:
            could_rank.append(
                self.DB.embedding_model == embedding_model
                if embedding_model is not None
                else self.DB.embedding_model.is_(None)
            )
        if not could_rank:
            return []
        found: List[Any] = self.list(
            agent_id=agent_id,
            filters=[or_(*could_rank)],
            sort_by="created_at",
            sort_order="desc",
            limit=RECALL_CANDIDATES,
        )
        return found

    def _ranked(
        self,
        agent_id: str,
        query: str,
        vector: Optional[List[float]],
        model: Optional[str],
        limit: int,
    ) -> List[Any]:
        terms = sorted(set(words(query)))
        found = self.candidates(agent_id, terms, bool(vector), model)
        return rank(found, query, vector, model, limit)

    async def recall(self, agent_id: str, query: str, limit: int) -> List[Any]:
        """The memories most related to ``query`` (the most recent, for an
        empty query). The read and the ranking run off the event loop."""
        if not query.strip():
            return await asyncio.to_thread(self.recent, agent_id, limit)
        vector, model = await embedding_of(query, self.requester.id)
        return await asyncio.to_thread(
            self._ranked, agent_id, query, vector, model, limit
        )

    @custom_route(
        method="POST",
        path="/remember",
        input_model=RememberRequest,
        output_model=MemoryModel,
        authentication_type="jwt",
        openapi_tags=("Memories",),
        summary="Keep a memory, embedded when an embedding model is configured",
        expose_in=(ExposeIn.REST,),
    )
    async def remember_route(self, body: RememberRequest) -> MemoryModel:
        kept: MemoryModel = await self.keep(
            body.agent_id, body.content, body.key, body.conversation_id, source="user"
        )
        return kept

    @custom_route(
        method="POST",
        path="/recall",
        input_model=RecallRequest,
        output_model=RecalledMemories,
        authentication_type="jwt",
        openapi_tags=("Memories",),
        summary="The memories most related to a query",
        expose_in=(ExposeIn.REST,),
    )
    async def recall_route(self, body: RecallRequest) -> RecalledMemories:
        return RecalledMemories(
            memories=await self.recall(body.agent_id, body.query, body.limit)
        )

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A LangGraph server (``langgraph dev``, a self-hosted deployment or
LangSmith's own) through its HTTP API.

``url`` is the server's address; its API key, when it wants one, goes in the
``x-api-key`` header. A server on a private network must be named in
``EGRESS_ALLOWED_HOSTS``. An answer is handed on, to an agent's turn that
re-sends and stores it, only within ``MAX_ANSWER_CHARACTERS``, and read no
further than that: the address is its user's choice."""

import json
from typing import Any, ClassVar, Dict, List, Optional, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ExternalErrors import (
    NotConfiguredExternalError,
    PermanentExternalError,
)
from zephyrex.extensions.langgraph.EXT_LangGraph import (
    MAX_AGENTS,
    RUN_TIMEOUT_SECONDS,
    AbstractLangGraphProvider,
)
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

MAX_ANSWER_CHARACTERS = 1_000_000
MAX_ERROR_CHARACTERS = 500
FAILED = "__error__"
MARK = "zephyrex_started_by"


class PRV_LangGraph_Server(AbstractLangGraphProvider):
    name: ClassVar[str] = "langgraph_server"
    friendly_name: ClassVar[str] = "LangGraph server"
    description: ClassVar[str] = "A server of LangGraph agents"
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        InstanceSetting("url", "The server's address (https://agents.example.com)"),
        InstanceSetting.api_key("API key, if the server wants one"),
    )

    @classmethod
    async def send(
        cls,
        instance: ProviderInstanceModel,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Any:
        base = str(cls.setting(instance, "url") or "").strip().rstrip("/")
        if not base:
            raise NotConfiguredExternalError(
                "LangGraph server address not configured", provider=cls.name
            )
        key = cls.setting(instance, "api_key")
        answer = await cls.http(instance, timeout).request(
            method,
            f"{base}{path}",
            json=body,
            headers={"x-api-key": key} if key else None,
            max_bytes=MAX_ANSWER_CHARACTERS,
        )
        # Escaped as it is handed on, it may be longer than it came.
        size = len(json.dumps(answer, default=str))
        if size > MAX_ANSWER_CHARACTERS:
            raise PermanentExternalError(
                f"LangGraph server: the answer is {size} characters, over the "
                f"{MAX_ANSWER_CHARACTERS} allowed",
                provider=cls.name,
            )
        return answer

    @classmethod
    def expected(cls, answer: Any, kind: type) -> Any:
        """``answer``, unless it is not what the API gives there: the address
        is then some other server's."""
        if not isinstance(answer, kind):
            raise PermanentExternalError(
                "the server did not answer as a LangGraph server", provider=cls.name
            )
        return answer

    @classmethod
    async def agents(cls, instance: ProviderInstanceModel) -> List[Dict[str, Any]]:
        found = await cls.send(
            instance, "POST", "/assistants/search", {"limit": MAX_AGENTS}
        )
        return [
            {
                "id": agent.get("assistant_id"),
                "name": agent.get("name"),
                "description": agent.get("description"),
                "graph": agent.get("graph_id"),
            }
            for agent in cls.expected(found, list)
            if isinstance(agent, dict)
        ]

    @classmethod
    async def start(cls, instance: ProviderInstanceModel, mark: str) -> str:
        asked = {"metadata": {MARK: mark}}
        made = cls.expected(await cls.send(instance, "POST", "/threads", asked), dict)
        return str(cls.expected(made.get("thread_id"), str))

    @classmethod
    async def mark_of(
        cls, instance: ProviderInstanceModel, thread_id: str
    ) -> Optional[str]:
        found = cls.expected(
            await cls.send(instance, "GET", f"/threads/{thread_id}"), dict
        )
        # Every thread says its metadata: one that doesn't can't be told whose
        # it is.
        mark = cls.expected(found.get("metadata"), dict).get(MARK)
        return None if mark is None else str(mark)

    @classmethod
    async def run(
        cls,
        instance: ProviderInstanceModel,
        asked: Dict[str, Any],
        thread_id: Optional[str],
    ) -> Any:
        where = f"/threads/{thread_id}" if thread_id is not None else ""
        state = await cls.send(
            instance, "POST", f"{where}/runs/wait", asked, RUN_TIMEOUT_SECONDS
        )
        # A run that failed is still answered with 200.
        failed = state.get(FAILED) if isinstance(state, dict) else None
        if failed is not None:
            told = failed if isinstance(failed, dict) else {"error": failed}
            why = f"{told.get('error')}: {told.get('message')}"
            raise PermanentExternalError(
                f"the LangGraph agent failed: {why[:MAX_ERROR_CHARACTERS]}",
                provider=cls.name,
            )
        return state

    @classmethod
    async def state(
        cls, instance: ProviderInstanceModel, thread_id: str
    ) -> Dict[str, Any]:
        found = await cls.send(instance, "GET", f"/threads/{thread_id}/state")
        state: Dict[str, Any] = cls.expected(found, dict)
        return state

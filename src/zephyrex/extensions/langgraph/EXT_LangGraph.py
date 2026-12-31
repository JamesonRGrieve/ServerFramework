# SPDX-License-Identifier: AGPL-3.0-or-later
"""Agents on LangGraph servers, called over the servers' own HTTP API
(AGInfrastructure #31): none of LangGraph's packages is needed here.

Each provider instance is one server. Every ability names its server (the
instance's name or id) and acts for the user named by ``requester_id``, so it
reaches only the servers (and so the stored keys) that user can see. A
thread, LangGraph's conversation, is marked with who started it, and is
nobody else's here. One started some other way has no mark: whoever may use
its server and knows its id may read it and go on from it.

A run is sent once. It may have acted before it failed, so a failure is the
caller's to judge and never sent again. A run the caller stops waiting for is
cancelled.

The other way round, a LangGraph agent uses this server's routes as tools
through its MCP endpoint (``MCP=true``; EXT.langgraph.md shows how).
"""

import hashlib
import hmac
from abc import abstractmethod
from typing import Any, ClassVar, Dict, List, Mapping, Optional, Set

from fastapi import HTTPException

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    AbstractStaticProvider,
    ability,
)
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.OffLoop import off_loop
from zephyrex.lib.ProviderHTTPClient import path_segment
from zephyrex.lib.SignedValues import signing_key
from zephyrex.logic.BLL_Providers import ProviderInstanceModel, ask_once

RUN_TIMEOUT_SECONDS = 300.0
MAX_AGENTS = 1000
MAX_NAME_LENGTH = 256
INTERRUPTS = "__interrupt__"


def thread_mark(user_id: str) -> str:
    """What a thread carries of who started it: the same for the same user,
    and nothing the LangGraph server can match to an id or make itself. A new
    JWT_SECRET makes every earlier thread nobody's here."""
    key = signing_key("langgraph-thread")
    return hmac.new(key, user_id.encode(), hashlib.sha256).hexdigest()


def run_request(
    agent: str,
    message: Optional[str],
    input: Optional[Dict[str, Any]],
    answer: Any,
    thread_id: Optional[str],
) -> Dict[str, Any]:
    """What a run is asked: exactly one of a ``message``, the graph's own
    ``input``, or the ``answer`` a paused thread waits for."""
    if not agent.strip() or len(agent) > MAX_NAME_LENGTH:
        raise InvalidInputExternalError(f"agent is 1-{MAX_NAME_LENGTH} characters")
    if sum(given is not None for given in (message, input, answer)) != 1:
        raise InvalidInputExternalError("give one of message, input and answer")
    asked: Dict[str, Any] = {"assistant_id": agent, "on_disconnect": "cancel"}
    if answer is not None:
        if thread_id is None:
            raise InvalidInputExternalError("an answer goes to a paused thread")
        return {**asked, "command": {"resume": answer}}
    if message is not None:
        if not message.strip():
            raise InvalidInputExternalError("the message is empty")
        input = {"messages": [{"role": "user", "content": message}]}
    return {**asked, "input": input}


def last_words(values: Mapping[str, Any]) -> Optional[str]:
    """The text of the agent's last message, in a state that keeps messages;
    None where the graph answers some other way."""
    messages = values.get("messages")
    for message in reversed(messages if isinstance(messages, list) else []):
        if not isinstance(message, dict) or message.get("type") != "ai":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return content
        parts = [
            str(part.get("text", ""))
            for part in (content if isinstance(content, list) else [])
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "".join(parts)
    return None


def outcome(state: Any, thread_id: Optional[str]) -> Dict[str, Any]:
    """A run's end: the state it left, the agent's words in it, and what it
    paused to ask (``questions``, answered by a run with ``answer``)."""
    values = state if isinstance(state, dict) else {"output": state}
    asked = values.get(INTERRUPTS)
    return {
        "thread_id": thread_id,
        "text": last_words(values),
        "questions": [
            question.get("value") if isinstance(question, dict) else question
            for question in (asked if isinstance(asked, list) else [])
        ],
        "values": {key: value for key, value in values.items() if key != INTERRUPTS},
    }


class AbstractLangGraphProvider(AbstractStaticProvider):
    """A way to reach a LangGraph server; each instance is one server."""

    name: ClassVar[str] = ""
    friendly_name: ClassVar[str] = ""
    description: ClassVar[str] = ""
    _abilities: ClassVar[Set[str]] = {
        "list_langgraph_agents",
        "start_langgraph_thread",
        "run_langgraph_agent",
        "read_langgraph_thread",
    }
    _env: ClassVar[Dict[str, Any]] = {}

    @classmethod
    @abstractmethod
    async def agents(cls, instance: ProviderInstanceModel) -> List[Dict[str, Any]]:
        """The server's agents (its assistants)."""

    @classmethod
    @abstractmethod
    async def start(cls, instance: ProviderInstanceModel, mark: str) -> str:
        """A new thread's id; the thread carries ``mark``."""

    @classmethod
    @abstractmethod
    async def mark_of(
        cls, instance: ProviderInstanceModel, thread_id: str
    ) -> Optional[str]:
        """The mark a thread carries, if any."""

    @classmethod
    @abstractmethod
    async def run(
        cls,
        instance: ProviderInstanceModel,
        asked: Dict[str, Any],
        thread_id: Optional[str],
    ) -> Any:
        """The state a run leaves, once it has ended."""

    @classmethod
    @abstractmethod
    async def state(
        cls, instance: ProviderInstanceModel, thread_id: str
    ) -> Dict[str, Any]:
        """A thread's state now."""

    @classmethod
    def services(cls) -> List[str]:
        return ["langgraph"]


class EXT_LangGraph(AbstractStaticExtension):
    name: ClassVar[str] = "langgraph"
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str] = "Agents on LangGraph servers, run from here"

    _env: ClassVar[Dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies([])
    _abilities: ClassVar[Set[str]] = {
        "list_langgraph_servers",
        *AbstractLangGraphProvider._abilities,
    }

    @classmethod
    @ability("list_langgraph_servers")
    @off_loop
    def list_langgraph_servers(cls, requester_id: str) -> List[Dict[str, Any]]:
        """The LangGraph servers the user can see: id, name and provider."""
        return cls.instances_of(requester_id)

    @classmethod
    @ability("list_langgraph_agents")
    async def list_langgraph_agents(
        cls, requester_id: str, server: str
    ) -> List[Dict[str, Any]]:
        """The server's agents: id, name, description, and the graph each
        runs."""
        result: List[Dict[str, Any]] = await cls.rotate_on_instance(
            server, "agents", requester_id=requester_id
        )
        return result

    @classmethod
    @ability("start_langgraph_thread")
    async def start_langgraph_thread(
        cls, requester_id: str, server: str
    ) -> Dict[str, Any]:
        """Start a thread, whose runs remember one another; it is the user's
        alone."""
        started: str = await cls.rotate_on_instance(
            server, "start", thread_mark(requester_id), requester_id=requester_id
        )
        return {"thread_id": started}

    @classmethod
    async def _check_thread(cls, requester_id: str, server: str, thread: str) -> None:
        """404 for a thread another user started."""
        mark: Optional[str] = await cls.rotate_on_instance(
            server, "mark_of", thread, requester_id=requester_id
        )
        if mark is not None and mark != thread_mark(requester_id):
            raise HTTPException(status_code=404, detail="Thread not found")

    @classmethod
    @ability("run_langgraph_agent")
    async def run_langgraph_agent(
        cls,
        requester_id: str,
        server: str,
        agent: str,
        message: Optional[str] = None,
        input: Optional[Dict[str, Any]] = None,
        answer: Any = None,
        thread_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run ``agent`` (its id, or its graph's name) to its end and return
        what it said. Give a ``message``, or the graph's own ``input``. With
        ``thread_id`` it goes on from the thread's earlier runs; without, it
        remembers nothing. An agent that paused lists its ``questions``: run
        it again on the same thread with an ``answer``."""
        asked = run_request(agent, message, input, answer, thread_id)
        thread = path_segment(thread_id, "thread_id") if thread_id is not None else None
        if thread is not None:
            await cls._check_thread(requester_id, server, thread)
        with ask_once():
            state = await cls.rotate_on_instance(
                server, "run", asked, thread, requester_id=requester_id
            )
        return outcome(state, thread)

    @classmethod
    @ability("read_langgraph_thread")
    async def read_langgraph_thread(
        cls, requester_id: str, server: str, thread_id: str
    ) -> Dict[str, Any]:
        """A thread as it stands: its state, the agent's last words, and what
        it waits to be told."""
        thread = path_segment(thread_id, "thread_id")
        await cls._check_thread(requester_id, server, thread)
        found: Dict[str, Any] = await cls.rotate_on_instance(
            server, "state", thread, requester_id=requester_id
        )
        values = found.get("values")
        state = dict(values) if isinstance(values, dict) else {"output": values}
        return outcome({**state, INTERRUPTS: found.get("interrupts")}, thread)

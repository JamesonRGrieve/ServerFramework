# SPDX-License-Identifier: AGPL-3.0-or-later
"""No ability in the AI section does synchronous work on the event loop
without awaiting something.

Abilities are coroutines by convention (their callers await them). One
whose body only calls synchronous managers is a plain ``def`` under
``lib.OffLoop.off_loop``: still awaitable, it runs on a worker thread. An
``async def`` ability here must await something; one that awaits nothing
fails this test until it is converted or listed in EXEMPT with the reason.
"""

import ast
import asyncio
import inspect
import threading
from pathlib import Path
from typing import Dict, Iterator, Tuple

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    SERVER_AUTHORITY,
    USER_AUTHORITY,
    ability_authority,
    is_stream,
)
from zephyrex.extensions.ai_agents.AbilityInvoker import (
    ability_to_tool_schema,
    acts_for_user,
)
from zephyrex.extensions.ai_agents.EXT_AI_Agents import EXT_AI_Agents
from zephyrex.extensions.ai_chains.EXT_AI_Chains import EXT_AI_Chains
from zephyrex.extensions.ai_memories.EXT_AI_Memories import EXT_AI_Memories
from zephyrex.extensions.ai_prompts.EXT_AI_Prompts import EXT_AI_Prompts
from zephyrex.extensions.ai_tuning.EXT_AI_Tuning import EXT_AI_Tuning
from zephyrex.extensions.local_ai import EXT_Local_AI as local_ai_module
from zephyrex.extensions.local_ai.EXT_Local_AI import EXT_Local_AI
from zephyrex.extensions.local_ai.LocalAI import AbstractLocalAIExtension

EXTENSIONS = Path(__file__).resolve().parents[1]
SECTION = (
    "ai_agents",
    "ai_chains",
    "ai_memories",
    "ai_prompts",
    "ai_tuning",
    "local_ai",
    "local_ai_gguf",
    "local_ai_torch",
    "websearch",
)

# async def abilities that await nothing, each with why it stays.
EXEMPT: Dict[str, str] = {}

CONVERTED = {
    EXT_AI_Agents: (
        "list_agents",
        "schedule_task",
        "list_tasks",
        "cancel_task",
        "grant_ability",
        "turn_activity",
        "link_conversation",
        "unlink_conversation",
    ),
    EXT_AI_Chains: ("list_chains", "get_chain_run", "cancel_chain_run"),
    EXT_AI_Memories: ("recent_memories", "forget_memory"),
    EXT_AI_Prompts: ("list_prompts", "get_prompt", "build_prompt", "save_prompt"),
    EXT_AI_Tuning: ("validate_tuning_dataset", "list_tuning_jobs", "get_tuning_job"),
    EXT_Local_AI: ("loaded_models",),
    AbstractLocalAIExtension: ("list_local_models",),
}

# Converted abilities marked authority="server" though they take a requester.
MARKED_SERVER = {"grant_ability": SERVER_AUTHORITY}


def _is_ability(function: ast.AsyncFunctionDef) -> bool:
    return any(
        ast.unparse(decorator).startswith("ability")
        for decorator in function.decorator_list
    )


def _awaits(function: ast.AsyncFunctionDef) -> bool:
    awaiting = (ast.Await, ast.AsyncFor, ast.AsyncWith, ast.Yield, ast.YieldFrom)
    return any(isinstance(node, awaiting) for node in ast.walk(function))


def _await_free_abilities() -> Iterator[Tuple[str, int]]:
    for name in SECTION:
        for path in sorted((EXTENSIONS / name).glob("*.py")):
            if path.name.endswith("_test.py") or path.name == "conftest.py":
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.AsyncFunctionDef)
                    and _is_ability(node)
                    and not _awaits(node)
                ):
                    yield f"{name}/{path.name} {node.name}", node.lineno


def test_no_async_ability_awaits_nothing():
    found = dict(_await_free_abilities())
    unlisted = sorted(f"{key} (line {line})" for key, line in found.items())
    unlisted = [entry for entry in unlisted if entry.rsplit(" (", 1)[0] not in EXEMPT]
    assert not unlisted, (
        "These abilities are async def but await nothing, so their "
        "synchronous work runs on the event loop: make each a plain def "
        "under @off_loop.\n" + "\n".join(unlisted)
    )
    # An exemption that no longer applies is dropped, so the list only shrinks.
    assert set(EXEMPT) <= set(found), set(EXEMPT) - set(found)


@pytest.mark.parametrize(
    "extension,name",
    [(extension, name) for extension, names in CONVERTED.items() for name in names],
)
def test_a_converted_ability_keeps_its_face(extension, name):
    """Still awaitable; its own signature, docs and authority, as the
    catalogue and the agents' tool lists read them."""
    method = getattr(extension, name)
    assert inspect.iscoroutinefunction(method)
    assert not inspect.iscoroutinefunction(inspect.unwrap(method))
    # The wrapper carries the function's own doc (some have none) and name.
    assert method.__doc__ == inspect.unwrap(method).__doc__
    assert method.__name__ == name
    assert ability_to_tool_schema(name, method)["function"]["name"] == name
    # Its authority survives the wrapper: a marked one stays the server's.
    takes_requester = "requester_id" in inspect.signature(method).parameters
    expected = MARKED_SERVER.get(
        name, USER_AUTHORITY if takes_requester else SERVER_AUTHORITY
    )
    assert ability_authority(method) == expected
    assert acts_for_user(method) == (expected == USER_AUTHORITY)
    assert not is_stream(method)


async def test_a_converted_ability_does_not_stall_the_loop(monkeypatch):
    loop_thread = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    ran_on, released_in_time = [], []

    class Held:
        def summaries(self):
            ran_on.append(threading.get_ident())
            started.set()
            # On the loop this blocks the very task that would release it.
            released_in_time.append(release.wait(5))
            return [{"id": "held"}]

    monkeypatch.setattr(local_ai_module, "LOADED_MODELS", Held())
    call = asyncio.ensure_future(EXT_Local_AI.loaded_models())
    while not started.is_set():
        await asyncio.sleep(0.01)
    ticked = await asyncio.wait_for(asyncio.sleep(0, result="ticked"), 1)
    release.set()
    assert ticked == "ticked"
    assert await call == [{"id": "held"}]
    assert released_in_time == [True]
    assert ran_on and loop_thread not in ran_on

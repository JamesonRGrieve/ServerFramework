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
from types import SimpleNamespace
from typing import Any, Callable, Dict, FrozenSet, Iterator, Tuple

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
from zephyrex.extensions.ai_memories import BLL_AI_Memories as memories_module
from zephyrex.extensions.ai_chains.EXT_AI_Chains import EXT_AI_Chains
from zephyrex.extensions.ai_memories.EXT_AI_Memories import EXT_AI_Memories
from zephyrex.extensions.ai_prompts.EXT_AI_Prompts import EXT_AI_Prompts
from zephyrex.extensions.ai_tuning import BLL_AI_Tuning as tuning_module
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

# async def abilities that await real work. Reviewed: every synchronous
# database or CPU-heavy call they make runs off the loop (call_off_loop,
# asyncio.to_thread), or they only hand on to a coroutine.
REVIEWED: FrozenSet[str] = frozenset(
    {
        "ai_memories EXT_AI_Memories.keep_memory",
        "ai_memories EXT_AI_Memories.recall_memories",
        "ai_tuning EXT_AI_Tuning.create_tuning_job",
        "ai_tuning EXT_AI_Tuning.refresh_tuning_job",
        "ai_tuning EXT_AI_Tuning.cancel_tuning_job",
        "ai_tuning EXT_AI_Tuning.tuning_job_events",
        "ai_tuning EXT_AI_Tuning.tuning_job_checkpoints",
        "ai_tuning EXT_AI_Tuning.list_provider_tuning_jobs",
        "local_ai EXT_Local_AI.detect_hardware",
        "local_ai EXT_Local_AI.unload_all_models",
        "local_ai AbstractLocalAIExtension.download_model",
        "local_ai AbstractLocalAIExtension.load_model",
        "local_ai AbstractLocalAIExtension.unload_model",
        "local_ai AbstractLocalAIExtension.chat",
        "local_ai AbstractLocalAIExtension.generate_text",
        "local_ai AbstractLocalAIExtension.complete_text",
        "local_ai AbstractLocalAIExtension.embed",
        "local_ai_torch EXT_Local_AI_Torch.transcribe",
        "websearch EXT_Websearch.web_search",
        "websearch EXT_Websearch.fetch_page",
        "websearch EXT_Websearch.research",
        # The turn executor and the chain engine read and write their
        # records off the loop between model calls (TurnOffLoop_test,
        # ChainOffLoop_test).
        "ai_agents EXT_AI_Agents.take_turn",
        "ai_chains EXT_AI_Chains.run_chain",
    }
)

# Still to fix.
PENDING: FrozenSet[str] = frozenset()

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


def _async_abilities() -> FrozenSet[str]:
    """``"<extension> <Class>.<method>"`` for every async def ability."""
    found = set()
    for name in SECTION:
        for path in sorted((EXTENSIONS / name).glob("*.py")):
            if path.name.endswith("_test.py") or path.name == "conftest.py":
                continue
            tree = ast.parse(path.read_text())
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
                for method in cls.body:
                    if isinstance(method, ast.AsyncFunctionDef) and _is_ability(method):
                        found.add(f"{name} {cls.name}.{method.name}")
    return frozenset(found)


def test_every_async_ability_is_reviewed_or_pending():
    unlisted = _async_abilities() - REVIEWED - PENDING
    assert not unlisted, (
        "an async ability may do synchronous work on the event loop: run "
        "each synchronous call through call_off_loop and list it in "
        f"REVIEWED: {sorted(unlisted)}"
    )


def test_a_listed_ability_is_still_an_async_ability():
    """A fixed or removed one leaves the lists, so PENDING only shrinks."""
    stale = (REVIEWED | PENDING) - _async_abilities()
    assert not stale, f"no longer async abilities; drop them: {sorted(stale)}"
    assert not REVIEWED & PENDING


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


async def _runs_off_the_loop(
    monkeypatch: Any, owner: Any, name: str, result: Any, call: Callable[[], Any]
) -> Any:
    """Hold ``owner.name`` while ``call()`` runs; assert the loop kept
    ticking and the held call ran on another thread. ``call``'s result."""
    loop_thread = threading.get_ident()
    started, release = threading.Event(), threading.Event()
    ran_on, released_in_time = [], []

    def held(*args: Any, **kwargs: Any) -> Any:
        ran_on.append(threading.get_ident())
        started.set()
        # On the loop this blocks the very task that would release it.
        released_in_time.append(release.wait(5))
        return result

    monkeypatch.setattr(owner, name, held)
    task = asyncio.ensure_future(call())
    while not started.is_set():
        await asyncio.sleep(0.01)
    ticked = await asyncio.wait_for(asyncio.sleep(0, result="ticked"), 1)
    release.set()
    answer = await task
    assert ticked == "ticked"
    assert released_in_time == [True]
    assert ran_on and loop_thread not in ran_on
    return answer


def _bare(cls: Any) -> Any:
    """A manager with no database: each test stubs what it calls."""
    return cls.__new__(cls)


async def test_keeping_a_memory_writes_it_off_the_loop(monkeypatch):
    async def no_embedding(text: str, requester_id: Any = None) -> Tuple[None, None]:
        return None, None

    class Memories(memories_module.MemoryManager):
        @property
        def requester(self) -> Any:
            return SimpleNamespace(id="user-1")

        @requester.setter
        def requester(self, value: Any) -> None:
            pass

    monkeypatch.setattr(memories_module, "embedding_of", no_embedding)
    manager = _bare(Memories)
    kept = await _runs_off_the_loop(
        monkeypatch,
        manager,
        "create",
        "the memory",
        lambda: manager.keep("agent-1", "remember this"),
    )
    assert kept == "the memory"


class _Provider:
    name = "fake"

    @staticmethod
    async def upload_dataset(instance: Any, data: bytes, filename: str) -> Dict:
        return {"file_id": f"file-{filename}"}

    @staticmethod
    async def create_job(*args: Any) -> Dict[str, Any]:
        return {"provider_job_id": "job-1", "status": "queued"}

    @staticmethod
    async def get_job(instance: Any, job_id: str) -> Dict[str, Any]:
        return {"status": "running"}


async def test_a_submitted_dataset_is_checked_off_the_loop(monkeypatch):
    """checked_dataset parses every line, up to the dataset cap."""
    manager = _bare(tuning_module.TuningJobManager)
    monkeypatch.setattr(
        manager, "account", lambda *a, **k: (_Provider, object()), raising=False
    )
    monkeypatch.setattr(manager, "create", lambda **job: job, raising=False)
    job = await _runs_off_the_loop(
        monkeypatch,
        tuning_module,
        "checked_dataset",
        b"{}\n",
        lambda: manager.submit(
            provider_instance_id="account-1",
            base_model="base",
            training_data="ignored: the check is held",
        ),
    )
    assert job["provider_job_id"] == "job-1"


async def test_a_refresh_reads_and_mirrors_off_the_loop(monkeypatch):
    class Record:
        id, provider_instance_id, provider_job_id = "row-1", "account-1", "job-1"

    manager = _bare(tuning_module.TuningJobManager)
    monkeypatch.setattr(
        manager, "account", lambda *a, **k: (_Provider, object()), raising=False
    )
    mirrored = []
    monkeypatch.setattr(
        manager,
        "mirror",
        lambda record, job: mirrored.append(job) or "mirrored",
        raising=False,
    )
    answer = await _runs_off_the_loop(
        monkeypatch, manager, "editable", Record(), lambda: manager.refresh("row-1")
    )
    assert answer == "mirrored" and mirrored == [{"status": "running"}]

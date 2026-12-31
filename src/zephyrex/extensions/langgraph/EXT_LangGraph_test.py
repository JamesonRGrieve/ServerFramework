# SPDX-License-Identifier: AGPL-3.0-or-later
"""LangGraph agents: what a run is asked and what it answers, a stand-in
server spoken to as LangGraph's own client speaks to one, a failed run never
sent again, and a user's server reached by nobody else."""

import json
import uuid
from typing import Any, Dict, Iterator, List

import httpx
import pytest
from fastapi import HTTPException

from zephyrex.extensions.conftest import extension_app_lifetime
from zephyrex.extensions.ExternalErrors import (
    AuthExternalError,
    InvalidInputExternalError,
    NotConfiguredExternalError,
    PermanentExternalError,
)
from zephyrex.extensions.langgraph import EXT_LangGraph as ext
from zephyrex.extensions.langgraph import PRV_LangGraph_Server as module
from zephyrex.extensions.langgraph.EXT_LangGraph import (
    RUN_TIMEOUT_SECONDS,
    EXT_LangGraph,
    last_words,
    outcome,
    run_request,
    thread_mark,
)
from zephyrex.extensions.langgraph.PRV_LangGraph_Server import PRV_LangGraph_Server
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.testing.AbilityProbes import assert_abilities_flat
from zephyrex.testing.factories import provider_instance_as
from zephyrex.testing.network import (  # noqa: F401 - stand_in is a fixture
    StandIn,
    stand_in,
)

HOST = "agents.example.com"
URL = f"https://{HOST}"
KEY = "test-langgraph-key"
ROOT = env("ROOT_ID")
THREAD = "5b7f7f2e-3f0b-4a52-9f0e-2d8f0f6f1c11"
SAID = {
    "messages": [
        {"type": "human", "content": "Hello"},
        {"type": "ai", "content": [{"type": "text", "text": "Hi there"}]},
    ]
}


@pytest.fixture(scope="module")
def extension_app(request: pytest.FixtureRequest) -> Iterator[Any]:
    """This extension's app with the auth companions: tests here look provider
    instances up as a user, which the permission query needs them for."""
    yield from extension_app_lifetime(request, with_companions=True)


def a_user(registry: Any) -> str:
    """A new user's id."""
    users = UserModel.DB(registry.DB.manager.Base)
    email = f"langgraph-{uuid.uuid4().hex}@example.com"
    user: Any = users.create(
        requester_id=env("SYSTEM_ID"),
        model_registry=registry,
        return_type="dto",
        override_dto=UserModel,
        email=email,
        username=email.split("@")[0],
        first_name="Test",
        last_name="User",
        display_name="Test User",
    )
    return str(user.id)


def a_thread(metadata: Dict[str, str]) -> httpx.Response:
    return httpx.Response(200, json={"thread_id": THREAD, "metadata": metadata})


def sent(request: httpx.Request) -> Any:
    return json.loads(request.content)


class TestRequests:
    def test_a_message_becomes_the_graphs_input(self) -> None:
        assert run_request("agent", "Hello", None, None, None) == {
            "assistant_id": "agent",
            "on_disconnect": "cancel",
            "input": {"messages": [{"role": "user", "content": "Hello"}]},
        }

    def test_an_input_of_the_graphs_own(self) -> None:
        asked = run_request("agent", None, {"topic": "bees"}, None, None)
        assert asked["input"] == {"topic": "bees"}

    def test_an_answer_resumes_a_thread(self) -> None:
        asked = run_request("agent", None, None, False, THREAD)
        assert asked["command"] == {"resume": False} and "input" not in asked

    @pytest.mark.parametrize(
        "agent, message, given, answer, thread",
        [
            ("", "Hello", None, None, None),
            ("a" * 257, "Hello", None, None, None),
            ("agent", None, None, None, None),
            ("agent", "Hello", {"topic": "bees"}, None, None),
            ("agent", "  ", None, None, None),
            ("agent", None, None, "yes", None),
        ],
    )
    def test_what_makes_no_run(
        self, agent: str, message: Any, given: Any, answer: Any, thread: Any
    ) -> None:
        with pytest.raises(InvalidInputExternalError):
            run_request(agent, message, given, answer, thread)


def test_a_mark_is_its_users_and_this_servers(monkeypatch: pytest.MonkeyPatch) -> None:
    ann = thread_mark("ann")
    assert ann == thread_mark("ann") != thread_mark("bob")
    monkeypatch.setattr(ext, "signing_key", lambda context: b"another server's")
    assert thread_mark("ann") != ann


class TestAnswers:
    def test_the_agents_last_words(self) -> None:
        assert last_words(SAID) == "Hi there"
        assert last_words({"messages": [{"type": "ai", "content": "Plain"}]}) == "Plain"
        assert last_words({"messages": [{"type": "human", "content": "x"}]}) is None
        assert last_words({"report": "done"}) is None

    def test_a_paused_run_says_what_it_asks(self) -> None:
        paused = {**SAID, "__interrupt__": [{"value": "Send it?", "id": "1"}]}
        assert outcome(paused, THREAD) == {
            "thread_id": THREAD,
            "text": "Hi there",
            "questions": ["Send it?"],
            "values": SAID,
        }

    def test_a_graph_that_answers_no_state(self) -> None:
        assert outcome("done", None)["values"] == {"output": "done"}


class TestServer:
    @pytest.fixture
    def server(self, provider_instance: Any) -> Any:
        return provider_instance(
            PRV_LangGraph_Server, api_key=KEY, settings={"url": f"{URL}/"}
        )

    async def test_its_agents(self, server: Any, stand_in: StandIn) -> None:
        agent = {
            "assistant_id": "a1",
            "graph_id": "research",
            "name": "Researcher",
            "description": None,
            "config": {"secret": "kept"},
        }
        stand_in.on(HOST, httpx.Response(200, json=[agent]), "/assistants/search")
        assert await PRV_LangGraph_Server.agents(server) == [
            {
                "id": "a1",
                "name": "Researcher",
                "description": None,
                "graph": "research",
            }
        ]
        [request] = stand_in.to(HOST)
        assert request.method == "POST" and request.headers["x-api-key"] == KEY

    async def test_a_run_on_a_thread_and_without_one(
        self, server: Any, stand_in: StandIn
    ) -> None:
        stand_in.on(HOST, httpx.Response(200, json=SAID))
        asked = run_request("agent", "Hello", None, None, None)
        assert await PRV_LangGraph_Server.run(server, asked, THREAD) == SAID
        assert await PRV_LangGraph_Server.run(server, asked, None) == SAID
        assert [r.url.path for r in stand_in.to(HOST)] == [
            f"/threads/{THREAD}/runs/wait",
            "/runs/wait",
        ]
        assert sent(stand_in.to(HOST)[0]) == asked

    async def test_a_new_thread(self, server: Any, stand_in: StandIn) -> None:
        stand_in.on(HOST, httpx.Response(200, json={"thread_id": THREAD}), "/threads")
        assert await PRV_LangGraph_Server.start(server, "ann") == THREAD
        [request] = stand_in.to(HOST)
        assert sent(request) == {"metadata": {module.MARK: "ann"}}

    @pytest.mark.parametrize(
        "carried, mark", [({module.MARK: "ann"}, "ann"), ({}, None)]
    )
    async def test_whose_a_thread_is(
        self, server: Any, stand_in: StandIn, carried: Dict[str, str], mark: Any
    ) -> None:
        stand_in.on(HOST, a_thread(carried), f"/threads/{THREAD}")
        assert await PRV_LangGraph_Server.mark_of(server, THREAD) == mark

    async def test_a_thread_that_does_not_say(
        self, server: Any, stand_in: StandIn
    ) -> None:
        stand_in.on(HOST, httpx.Response(200, json={"thread_id": THREAD}))
        with pytest.raises(PermanentExternalError, match="not answer as"):
            await PRV_LangGraph_Server.mark_of(server, THREAD)

    async def test_a_failed_run(self, server: Any, stand_in: StandIn) -> None:
        failed = {"__error__": {"error": "ValueError", "message": "no such tool"}}
        stand_in.on(HOST, httpx.Response(200, json=failed))
        with pytest.raises(PermanentExternalError, match="ValueError: no such tool"):
            await PRV_LangGraph_Server.run(server, {}, None)

    async def test_another_kind_of_server(self, server: Any, stand_in: StandIn) -> None:
        stand_in.on(HOST, httpx.Response(200, json={"hello": "world"}))
        with pytest.raises(PermanentExternalError, match="not answer as"):
            await PRV_LangGraph_Server.agents(server)
        with pytest.raises(PermanentExternalError, match="not answer as"):
            await PRV_LangGraph_Server.start(server, "ann")

    async def test_a_refused_key(self, server: Any, stand_in: StandIn) -> None:
        stand_in.on(HOST, httpx.Response(401, json={"detail": "no"}))
        with pytest.raises(AuthExternalError):
            await PRV_LangGraph_Server.agents(server)

    async def test_an_answer_too_long_to_hand_on(
        self, server: Any, stand_in: StandIn, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(module, "MAX_ANSWER_CHARACTERS", 10)
        stand_in.on(HOST, httpx.Response(200, json=SAID))
        with pytest.raises(PermanentExternalError, match="over the 10 bytes allowed"):
            await PRV_LangGraph_Server.run(server, {}, None)

    async def test_only_a_run_may_take_minutes(
        self, server: Any, stand_in: StandIn
    ) -> None:
        stand_in.on(HOST, httpx.Response(200, json={"thread_id": THREAD}))
        await PRV_LangGraph_Server.start(server, "ann")
        await PRV_LangGraph_Server.run(server, {}, None)
        waits = [r.extensions["timeout"]["read"] for r in stand_in.to(HOST)]
        assert waits == [30.0, RUN_TIMEOUT_SECONDS]

    async def test_no_address(self, provider_instance: Any) -> None:
        unset = provider_instance(PRV_LangGraph_Server, settings={"url": ""})
        with pytest.raises(NotConfiguredExternalError):
            await PRV_LangGraph_Server.agents(unset)


class TestAbilities:
    @pytest.fixture
    def server(
        self, provider_instance: Any, rotation_over: Any, monkeypatch: Any
    ) -> Any:
        made = provider_instance(PRV_LangGraph_Server, settings={"url": URL})
        monkeypatch.setattr(EXT_LangGraph, "_root_rotation_cache", rotation_over(made))
        return made

    async def test_a_conversation_that_pauses(
        self, server: Any, stand_in: StandIn
    ) -> None:
        def answer(request: httpx.Request) -> httpx.Response:
            asked = sent(request)
            if "command" in asked:
                return httpx.Response(200, json=SAID)
            paused = {**SAID, "__interrupt__": [{"value": "Send it?", "id": "1"}]}
            return httpx.Response(200, json=paused)

        stand_in.on(HOST, httpx.Response(200, json={"thread_id": THREAD}), "/threads")
        mine = {module.MARK: thread_mark(ROOT)}
        stand_in.on(HOST, a_thread(mine), f"/threads/{THREAD}")
        stand_in.on(HOST, answer, f"/threads/{THREAD}/runs/wait")
        started = await EXT_LangGraph.start_langgraph_thread(ROOT, server.name)
        thread = started["thread_id"]
        paused = await EXT_LangGraph.run_langgraph_agent(
            ROOT, server.name, "mailer", message="Write to Ann", thread_id=thread
        )
        assert paused["questions"] == ["Send it?"]
        done = await EXT_LangGraph.run_langgraph_agent(
            ROOT, server.name, "mailer", answer="yes", thread_id=thread
        )
        assert done["questions"] == [] and done["text"] == "Hi there"
        assert sent(stand_in.to(HOST)[-1])["command"] == {"resume": "yes"}

    async def test_a_thread_read_back(self, server: Any, stand_in: StandIn) -> None:
        state = {"values": SAID, "interrupts": [{"value": "Which?", "id": "2"}]}
        # Started some other way: it carries no mark.
        stand_in.on(HOST, a_thread({}), f"/threads/{THREAD}")
        stand_in.on(HOST, httpx.Response(200, json=state), f"/threads/{THREAD}/state")
        found = await EXT_LangGraph.read_langgraph_thread(ROOT, server.name, THREAD)
        assert (found["text"], found["questions"]) == ("Hi there", ["Which?"])

    async def test_a_thread_is_its_starters_alone(
        self, server: Any, stand_in: StandIn
    ) -> None:
        theirs = {module.MARK: thread_mark("someone else")}
        stand_in.on(HOST, a_thread(theirs), f"/threads/{THREAD}")
        for call in (
            EXT_LangGraph.read_langgraph_thread(ROOT, server.name, THREAD),
            EXT_LangGraph.run_langgraph_agent(
                ROOT, server.name, "mailer", message="Hello", thread_id=THREAD
            ),
        ):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404
        # Only whose it is was asked: nothing ran and nothing was read.
        assert {r.url.path for r in stand_in.to(HOST)} == {f"/threads/{THREAD}"}

    async def test_a_run_that_failed_is_not_sent_again(
        self, server: Any, stand_in: StandIn
    ) -> None:
        """It may have acted already."""
        stand_in.on(HOST, httpx.Response(503, text="busy"))
        with pytest.raises(HTTPException):
            await EXT_LangGraph.run_langgraph_agent(
                ROOT, server.name, "mailer", message="Write to Ann"
            )
        assert len(stand_in.to(HOST)) == 1

    @pytest.mark.parametrize("thread", ["../assistants", "a/b", ".."])
    async def test_a_thread_id_stays_one(
        self, server: Any, stand_in: StandIn, thread: str
    ) -> None:
        with pytest.raises(InvalidInputExternalError):
            await EXT_LangGraph.read_langgraph_thread(ROOT, server.name, thread)
        with pytest.raises(InvalidInputExternalError):
            await EXT_LangGraph.run_langgraph_agent(
                ROOT, server.name, "mailer", message="Hello", thread_id=thread
            )
        assert stand_in.to(HOST) == []

    async def test_a_users_server_is_theirs_alone(
        self,
        extension_app: Any,
        rotation_over: Any,
        monkeypatch: pytest.MonkeyPatch,
        stand_in: StandIn,
    ) -> None:
        registry = extension_app.state.model_registry
        owner, stranger = (a_user(registry) for _ in range(2))
        server = provider_instance_as(
            registry,
            PRV_LangGraph_Server.name,
            {"url": URL},
            requester_id=owner,
            scope="user",
            api_key=KEY,
        )
        monkeypatch.setattr(
            EXT_LangGraph, "_root_rotation_cache", rotation_over(server)
        )
        stand_in.on(HOST, httpx.Response(200, json=[]))

        def ids(servers: List[Dict[str, Any]]) -> List[str]:
            return [found["id"] for found in servers]

        assert str(server.id) in ids(await EXT_LangGraph.list_langgraph_servers(owner))
        assert await EXT_LangGraph.list_langgraph_agents(owner, server.name) == []
        others = await EXT_LangGraph.list_langgraph_servers(stranger)
        assert str(server.id) not in ids(others)
        for call in (
            EXT_LangGraph.list_langgraph_agents(stranger, server.name),
            EXT_LangGraph.start_langgraph_thread(stranger, str(server.id)),
            EXT_LangGraph.run_langgraph_agent(
                stranger, server.name, "mailer", message="Hello"
            ),
            EXT_LangGraph.read_langgraph_thread(stranger, server.name, THREAD),
        ):
            with pytest.raises(HTTPException) as refused:
                await call
            assert refused.value.status_code == 404
        assert len(stand_in.to(HOST)) == 1

    async def test_every_ability_reads_the_same_however_many_servers_there_are(
        self,
        extension_app: Any,
        rotation_over: Any,
        monkeypatch: pytest.MonkeyPatch,
        stand_in: StandIn,
    ) -> None:
        """The list is asked by someone with no server: the copies of a
        server belong to its owner."""
        registry = extension_app.state.model_registry
        owner, stranger = (a_user(registry) for _ in range(2))
        server = provider_instance_as(
            registry,
            PRV_LangGraph_Server.name,
            {"url": URL},
            requester_id=owner,
            scope="user",
            api_key=KEY,
        )
        monkeypatch.setattr(
            EXT_LangGraph, "_root_rotation_cache", rotation_over(server)
        )
        thread = f"/threads/{THREAD}"
        mine = a_thread({module.MARK: thread_mark(owner)})
        state = {"values": SAID, "interrupts": []}
        stand_in.on(HOST, httpx.Response(200, json=[]), "/assistants/search")
        stand_in.on(HOST, httpx.Response(200, json={"thread_id": THREAD}), "/threads")
        stand_in.on(HOST, mine, thread)
        stand_in.on(HOST, httpx.Response(200, json=state), f"{thread}/state")
        stand_in.on(HOST, httpx.Response(200, json=SAID), f"{thread}/runs/wait")
        ref, graph = str(server.id), EXT_LangGraph
        servers, start = graph.list_langgraph_servers, graph.start_langgraph_thread
        database = registry.database_manager
        tables = database.Base.metadata.tables
        await assert_abilities_flat(
            {
                "langgraph.list_langgraph_servers": lambda: servers(stranger),
                "langgraph.list_langgraph_agents": lambda: graph.list_langgraph_agents(
                    owner, ref
                ),
                "langgraph.start_langgraph_thread": lambda: start(owner, ref),
                "langgraph.run_langgraph_agent": lambda: graph.run_langgraph_agent(
                    owner, ref, "mailer", message="Hello", thread_id=THREAD
                ),
                "langgraph.read_langgraph_thread": lambda: graph.read_langgraph_thread(
                    owner, ref, THREAD
                ),
            },
            database.engine,
            [tables["provider_instances"], tables["provider_instance_settings"]],
        )

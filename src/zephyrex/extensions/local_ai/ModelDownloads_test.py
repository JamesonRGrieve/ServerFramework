# SPDX-License-Identifier: AGPL-3.0-or-later
"""The queue of model downloads (AGInYourPC #23): a request is answered at
once and its row tells how the download goes; the highest priority first, one
download per model, a dead one queued again."""

import asyncio
import hashlib
import json
import uuid
from typing import Any, Dict, Iterator, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.local_ai import BLL_Local_AI
from zephyrex.extensions.local_ai.BLL_Local_AI import (
    QUEUED,
    ModelDownloadManager,
    start_due,
)
from zephyrex.extensions.local_ai.EXT_Local_AI import EXT_Local_AI
from zephyrex.extensions.local_ai.LocalModels import models_root
from zephyrex.logic.BackgroundJob import DONE, FAILED, RUNNING, is_running_here
from zephyrex.testing.factories import create_user, provider_instance_as
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables

DOWNLOADS = "/v1/model_download"
REVISION = "0123456789abcdef0123456789abcdef01234567"
FILES = {"config.json": b"{}", "model.safetensors": b"weights"}


def run_due(registry: Any) -> List[str]:
    """Start what is due and wait for it to end; the ids started."""

    async def go() -> List[str]:
        loop = asyncio.get_running_loop()
        started = await asyncio.to_thread(start_due, registry, loop)
        while any(is_running_here(download) for download in started):
            await asyncio.sleep(0.02)
        return started

    return asyncio.run(go())


class TestModelDownloads(ExtensionServerMixin):
    extension_class = EXT_Local_AI
    # A model format, for its providers; no model is ever loaded.
    with_optional_extensions = ("local_ai_torch",)

    @pytest.fixture(autouse=True)
    def _nothing_left_open(self, server) -> Iterator[None]:
        yield
        downloads = self._downloads(server)
        for state in (QUEUED, RUNNING):
            for row in downloads.list(state=state):
                downloads.update(id=row.id, state=FAILED)

    @pytest.fixture
    def model(self, server, local_http_server, set_env, tmp_path):
        """Make a model instance of ``user``'s, its files on a local server."""
        set_env("LOCAL_AI_MODELS_DIR", str(tmp_path / "models"))

        def _model(user: Any, digests: Any = None) -> str:
            repo = f"test/{uuid.uuid4().hex}"
            source = local_http_server(
                {
                    f"/{repo}/resolve/{REVISION}/{path}": (200, {}, body)
                    for path, body in FILES.items()
                }
            )
            set_env("LOCAL_AI_MODEL_SOURCES", source.base_url)
            declared = {p: hashlib.sha256(b).hexdigest() for p, b in FILES.items()}
            instance = provider_instance_as(
                server.app.state.model_registry,
                "torch_embedding",
                {
                    "source": source.base_url,
                    "repo": repo,
                    "revision": REVISION,
                    "files": json.dumps(digests or declared),
                },
                requester_id=user.id,
                scope="user",
            )
            return str(instance.id)

        return _model

    def _downloads(self, server: Any) -> ModelDownloadManager:
        found: ModelDownloadManager = ModelDownloadManager.trusted(
            server.app.state.model_registry
        )
        return found

    def _user(self, server: Any) -> Any:
        user = create_user(server)
        server.cookies.clear()
        return user

    def _headers(self, user: Any) -> Dict[str, str]:
        return {"Authorization": f"Bearer {user.jwt}"}

    def _queue(self, server: Any, user: Any, model_id: str, priority: int = 0) -> Any:
        return server.post(
            f"{DOWNLOADS}/queue",
            json={"provider_instance_id": model_id, "priority": priority},
            headers=self._headers(user),
        )

    def _queued(self, server: Any, user: Any, model_id: str, priority: int = 0) -> str:
        response = self._queue(server, user, model_id, priority)
        assert response.status_code == 202, response.text
        row = response.json()
        assert row["state"] == QUEUED
        return str(row["id"])

    def test_a_download_is_accepted_then_done(self, server, model):
        user = self._user(server)
        download = self._queued(server, user, model(user))
        assert not list(models_root().rglob("*.safetensors"))

        assert run_due(server.app.state.model_registry) == [download]

        row = self._downloads(server).get(id=download)
        assert row.state == DONE, row.error
        assert (row.done, row.total, row.result) == (2, 2, {"files": 2})
        (weights,) = models_root().rglob("*.safetensors")
        assert weights.read_bytes() == FILES["model.safetensors"]
        seen = server.get(f"{DOWNLOADS}/{download}", headers=self._headers(user))
        assert seen.status_code == 200 and '"done"' in seen.text

    def test_a_file_that_does_not_match_fails_the_download(self, server, model):
        user = self._user(server)
        wrong = {path: "0" * 64 for path in FILES}
        download = self._queued(server, user, model(user, wrong))
        run_due(server.app.state.model_registry)
        row = self._downloads(server).get(id=download)
        assert row.state == FAILED
        assert "does not match its SHA-256" in row.error

    def test_asking_again_answers_with_the_open_request(self, server, model):
        user = self._user(server)
        wanted = model(user)
        first = self._queued(server, user, wanted)
        assert self._queued(server, user, wanted, priority=5) == first
        assert self._queued(server, user, wanted, priority=1) == first
        assert self._downloads(server).get(id=first).priority == 5

    def test_the_highest_priority_first_and_no_more_than_allowed(
        self, server, model, monkeypatch, set_env
    ):
        set_env("LOCAL_AI_MAX_DOWNLOADS", "2")
        started: List[str] = []
        monkeypatch.setattr(
            BLL_Local_AI, "start_job", lambda id, work, store: started.append(str(id))
        )
        user = self._user(server)
        low = self._queued(server, user, model(user), priority=-1)
        plain = self._queued(server, user, model(user))
        urgent = self._queued(server, user, model(user), priority=9)

        run_due(server.app.state.model_registry)

        assert started == [urgent, plain]
        assert self._downloads(server).get(id=low).state == QUEUED

    def test_one_download_per_model(self, server, model, monkeypatch, set_env):
        set_env("LOCAL_AI_MAX_DOWNLOADS", "4")
        monkeypatch.setattr(BLL_Local_AI, "start_job", lambda *a: None)
        user = self._user(server)
        wanted = model(user)
        first = self._queued(server, user, wanted)
        second = self._downloads(server).create(
            provider_instance_id=wanted, state=QUEUED
        )
        registry = server.app.state.model_registry
        assert run_due(registry) == [first]
        assert run_due(registry) == []
        self._downloads(server).update(id=first, state=DONE)
        assert run_due(registry) == [str(second.id)]

    def test_a_dead_download_is_queued_again(self, server, model, monkeypatch):
        def dead(row: Any, store: Any, on_stale: Any) -> bool:
            on_stale(row)
            return True

        monkeypatch.setattr(BLL_Local_AI, "check_stale", dead)
        user = self._user(server)
        download = self._queued(server, user, model(user))
        self._downloads(server).update(id=download, state=RUNNING, step="config.json")
        assert run_due(server.app.state.model_registry) == [download]
        assert self._downloads(server).get(id=download).state == DONE

    def test_only_a_model_the_user_can_use(self, server, model):
        owner, stranger = self._user(server), self._user(server)
        wanted = model(owner)
        assert self._queue(server, stranger, wanted).status_code == 404
        download = self._queued(server, owner, wanted)
        theirs = server.get(f"{DOWNLOADS}/{download}", headers=self._headers(stranger))
        assert theirs.status_code == 404
        unsigned = server.post(
            f"{DOWNLOADS}/queue", json={"provider_instance_id": wanted}
        )
        assert unsigned.status_code == 401

    def test_query_probes_flat_with_unrelated_data(self, server, model):
        user = self._user(server)
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.key in QUERY_PROBES
        ]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        context = ProbeContext(
            server=server,
            user=user,
            team=None,
            entity=None,
            headers=self._headers(user),
        )
        context.extra["model"] = model(user)
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "local_ai"),
        )


def _probe_queue(context: ProbeContext) -> Any:
    return context.server.post(
        f"{DOWNLOADS}/queue",
        json={"provider_instance_id": context.extra["model"]},
        headers=context.headers,
    )


QUERY_PROBES = {"ModelDownloadManager.queue_route": _probe_queue}

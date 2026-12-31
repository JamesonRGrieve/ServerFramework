# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every ability over PyTorch models does the same database work however
many model instances the database holds. The models are the tiny ones of
EXT_Local_AI_Torch_test, run for real on the CPU."""

from __future__ import annotations

import uuid
from typing import Any, Iterator, Tuple

import pytest

from zephyrex.extensions.conftest import extension_app_lifetime
from zephyrex.extensions.local_ai.LocalModels import LOADED_MODELS

# The module, not its classes: a Test* name bound here would be collected again.
from zephyrex.extensions.local_ai_torch import EXT_Local_AI_Torch_test as torch_tests
from zephyrex.extensions.local_ai_torch.EXT_Local_AI_Torch import EXT_Local_AI_Torch
from zephyrex.extensions.local_ai_torch.PRV_Torch_Embedding import PRV_Torch_Embedding
from zephyrex.extensions.local_ai_torch.PRV_Torch_TextGeneration import (
    PRV_Torch_TextGeneration,
)
from zephyrex.lib.Environment import env
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.BLL_Providers import (
    ProviderInstanceManager,
    ProviderInstanceSettingManager,
    ProviderManager,
)
from zephyrex.testing.AbilityProbes import assert_abilities_flat


@pytest.fixture(scope="module")
def extension_app(request: pytest.FixtureRequest) -> Iterator[Any]:
    """This extension's app with the auth companions: a model is looked up as
    the user asking, which the permission query needs them for."""
    yield from extension_app_lifetime(request, with_companions=True)


def a_user(registry: Any) -> str:
    """A new user's id."""
    name = f"torch-{uuid.uuid4().hex}"
    user: Any = UserModel.DB(registry.DB.manager.Base).create(
        requester_id=env("SYSTEM_ID"),
        model_registry=registry,
        return_type="dto",
        override_dto=UserModel,
        email=f"{name}@example.com",
        username=name,
        first_name="Test",
        last_name="User",
        display_name="Test User",
    )
    return str(user.id)


@torch_tests.needs_models
class TestQueriesStayFlat:
    @pytest.fixture
    def owned(self, extension_app, rotation_over, monkeypatch) -> Iterator[Any]:
        """A user, and the ids of a text model and an encoder of theirs."""
        registry = extension_app.state.model_registry
        root = {"model_registry": registry, "requester_id": env("ROOT_ID")}
        owner = a_user(registry)

        def model(provider: Any, declared: Any, **extra: str) -> Any:
            instance = ProviderInstanceManager(
                model_registry=registry, requester_id=owner
            ).create(
                name=f"queries_{uuid.uuid4().hex[:8]}",
                provider_id=ProviderManager(**root).get(name=provider.name).id,
                scope="user",
            )
            for key, value in torch_tests.settings(declared, **extra).items():
                ProviderInstanceSettingManager(**root).create(
                    provider_instance_id=instance.id, key=key, value=value
                )
            return instance

        text = model(PRV_Torch_TextGeneration, torch_tests.QWEN, max_tokens="4")
        encoder = model(PRV_Torch_Embedding, torch_tests.MINILM)
        monkeypatch.setattr(
            EXT_Local_AI_Torch, "_root_rotation_cache", rotation_over(text, encoder)
        )
        found: Tuple[str, str, str] = (owner, str(text.id), str(encoder.id))
        yield found
        for instance_id in found[1:]:
            LOADED_MODELS.unload(instance_id)

    async def test_however_many_models_there_are(self, extension_app, owned):
        """What lists models is asked by someone with none: the copies of a
        model belong to its owner."""
        owner, text, encoder = owned
        registry = extension_app.state.model_registry
        nobody, ai = a_user(registry), EXT_Local_AI_Torch
        on_text = {"model": text, "requester_id": owner}
        on_encoder = {"model": encoder, "requester_id": owner}
        hello = torch_tests.HELLO
        database = registry.database_manager
        tables = database.Base.metadata.tables
        await assert_abilities_flat(
            {
                "local_ai_torch.check_requirements": lambda: ai.check_requirements(
                    nobody
                ),
                "local_ai_torch.list_local_models": lambda: ai.list_local_models(
                    nobody
                ),
                "local_ai_torch.download_model": lambda: ai.download_model(owner, text),
                "local_ai_torch.load_model": lambda: ai.load_model(owner, text),
                "local_ai_torch.chat": lambda: ai.chat(hello, **on_text),
                "local_ai_torch.generate_text": lambda: ai.generate_text(
                    "Hello", **on_text
                ),
                "local_ai_torch.complete_text": lambda: ai.complete_text(
                    "Hello", **on_text
                ),
                "local_ai_torch.embed": lambda: ai.embed(["Hello"], **on_encoder),
                "local_ai_torch.unload_model": lambda: ai.unload_model(owner, text),
            },
            database.engine,
            [
                tables["provider_instances"],
                tables["provider_instance_settings"],
                tables["provider_instance_usages"],
            ],
        )

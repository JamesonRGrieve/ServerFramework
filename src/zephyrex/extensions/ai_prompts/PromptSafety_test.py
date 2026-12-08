# SPDX-License-Identifier: AGPL-3.0-or-later
"""What building a prompt may make, and what a ROOT caller builds from.

Holes these close:

- a build had no bound: a 200,000-character prompt of ``{A}`` repeated and a
  long value for ``A`` (or a long default) built hundreds of megabytes on a
  worker for one request. A build that would pass MAX_BUILT_CHARACTERS is
  now refused before its text is made;
- ROOT's reads are audit reads and return soft-deleted rows, so an ability
  called as ROOT (a ROOT-owned agent's) listed, read and built deleted
  prompts, and filled a live prompt from a deleted argument's default. The
  abilities and the build now read live rows only; ROOT's plain reads of
  /v1/prompt stay audit reads.

A value is never read as a variable: filling is one pass, so a value
holding ``{OTHER}`` stays as written (pinned here; it already held)."""

from typing import Any

import pytest
from fastapi import HTTPException

from zephyrex.database.AbstractDatabaseEntity import audit_reads
from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import PromptManager
from zephyrex.extensions.ai_prompts.EXT_AI_Prompts import EXT_AI_Prompts
from zephyrex.lib.Environment import env
from zephyrex.pydantic2.registry import ModelRegistry


class TestBuilding(ExtensionServerMixin):
    extension_class = EXT_AI_Prompts

    @pytest.fixture(autouse=True)
    def attached(self, server, monkeypatch) -> None:
        registry = server.app.state.model_registry
        monkeypatch.setattr(
            ModelRegistry, "attached", classmethod(lambda cls: registry)
        )

    @pytest.fixture
    def registry(self, server) -> Any:
        return server.app.state.model_registry

    async def test_a_value_is_not_read_as_a_variable(self, admin_a):
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "One pass", "{A}|{B}")
        built = await EXT_AI_Prompts.build_prompt(
            admin_a.id, saved["id"], {"A": "{B}", "B": "b"}
        )
        assert built == {"text": "{B}|b", "missing": []}

    async def test_a_build_past_the_limit_is_refused(self, admin_a):
        # 3,000 characters of prompt and a 2,000-character value: 2,000,000.
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "Wide", "{A}" * 1000)
        with pytest.raises(HTTPException) as refused:
            await EXT_AI_Prompts.build_prompt(
                admin_a.id, saved["id"], {"A": "x" * 2000}
            )
        assert refused.value.status_code == 422
        assert "characters" in str(refused.value.detail)

    async def test_a_long_default_counts_too(self, admin_a, registry):
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "Wide", "{A}" * 1000)
        prompts = PromptManager(requester_id=admin_a.id, model_registry=registry)
        (argument,) = prompts.arguments.list(prompt_id=saved["id"])
        prompts.arguments.update(argument.id, default_value="x" * 2000)
        with pytest.raises(HTTPException) as refused:
            prompts.build(saved["id"], {})
        assert refused.value.status_code == 422

    async def test_a_build_within_the_limit_is_made(self, admin_a):
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "Narrow", "{A}" * 10)
        built = await EXT_AI_Prompts.build_prompt(
            admin_a.id, saved["id"], {"A": "x" * 100}
        )
        assert built["text"] == "x" * 1000

    async def test_root_builds_without_a_deleted_arguments_default(
        self, admin_a, registry
    ):
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "Tone", "Be {TONE}.")
        prompts = PromptManager(requester_id=admin_a.id, model_registry=registry)
        (argument,) = prompts.arguments.list(prompt_id=saved["id"])
        prompts.arguments.update(argument.id, default_value="rude")
        prompts.arguments.delete(argument.id)
        root = env("ROOT_ID")
        built = await EXT_AI_Prompts.build_prompt(root, saved["id"])
        assert built == {"text": "Be {TONE}.", "missing": ["TONE"]}
        fetched = await EXT_AI_Prompts.get_prompt(root, saved["id"])
        assert fetched["arguments"] == {}
        assert PromptManager(requester_id=root, model_registry=registry).build(
            saved["id"], {}
        ) == {"text": "Be {TONE}.", "missing": ["TONE"]}

    async def test_root_neither_lists_reads_nor_builds_a_deleted_prompt(
        self, admin_a, registry
    ):
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "Gone", "{X}")
        PromptManager(requester_id=admin_a.id, model_registry=registry).delete(
            saved["id"]
        )
        root = env("ROOT_ID")
        listed = {p["id"] for p in await EXT_AI_Prompts.list_prompts(root)}
        assert saved["id"] not in listed
        with pytest.raises(HTTPException) as unread:
            await EXT_AI_Prompts.get_prompt(root, saved["id"])
        assert unread.value.status_code == 404
        with pytest.raises(HTTPException) as unbuilt:
            await EXT_AI_Prompts.build_prompt(root, saved["id"])
        assert unbuilt.value.status_code == 404
        with pytest.raises(HTTPException):
            PromptManager(requester_id=root, model_registry=registry).build(
                saved["id"], {}
            )

    async def test_roots_plain_read_is_live_and_its_audit_read_is_not(
        self, admin_a, registry
    ):
        """ROOT's reads are live like anyone's: a deleted prompt is a 404 to
        a plain get, and only an explicit audit read returns it."""
        saved = await EXT_AI_Prompts.save_prompt(admin_a.id, "Audited", "{X}")
        PromptManager(requester_id=admin_a.id, model_registry=registry).delete(
            saved["id"]
        )
        root = PromptManager(requester_id=env("ROOT_ID"), model_registry=registry)
        with pytest.raises(HTTPException) as plain:
            root.get(id=saved["id"])
        assert plain.value.status_code == 404
        with audit_reads():
            assert root.get(id=saved["id"]).id == saved["id"]

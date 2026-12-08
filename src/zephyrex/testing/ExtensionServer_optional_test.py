# SPDX-License-Identifier: AGPL-3.0-or-later
"""Every extension test server booted the extension's optional dependencies
(conversations: the whole ai tree) whether or not its tests used them."""

from zephyrex.extensions.AbstractEXTTest import server_extensions
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations


def test_a_server_leaves_optional_dependencies_out() -> None:
    optional = [d.name for d in EXT_Conversations.dependencies.ext if d.optional]
    assert "ai" in optional, "conversations no longer has an optional ai: pick another"
    assert "ai" not in server_extensions(EXT_Conversations)
    required = [d.name for d in EXT_Conversations.dependencies.ext if not d.optional]
    assert set(required) <= set(server_extensions(EXT_Conversations))


def test_a_class_can_ask_for_an_optional_dependency() -> None:
    assert "ai" in server_extensions(EXT_Conversations, with_optional=("ai",))


def test_two_extension_lists_never_share_a_database(monkeypatch) -> None:
    """They did: the file was named by extension alone and outlives its app,
    so ai_prompts booted with conversations reopened the file an earlier
    module had migrated without it, where ai_prompts' migration had found no
    messages table, done nothing and been recorded as applied (messages had
    no prompt_id; SF Identity's full run, 2026-12-08)."""
    from zephyrex.extensions.AbstractEXTTest import server_db_prefix

    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    alone = server_db_prefix("ai_prompts")
    assert alone == "test.ai_prompts.gw3"
    with_conversations = server_db_prefix("ai_prompts", ("conversations",))
    assert with_conversations != alone
    assert server_db_prefix("ai_prompts", ("b", "a")) == server_db_prefix(
        "ai_prompts", ("a", "b")
    )

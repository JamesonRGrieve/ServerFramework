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

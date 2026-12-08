# SPDX-License-Identifier: AGPL-3.0-or-later
"""What an MCP server's answer may weigh before the client hands it on.

A tool's result, a resource and a prompt went back whole, and a list read
up to MAX_LIST_PAGES pages of any length: a hostile or broken server
answering megabytes had them passed to the caller (an agent's turn, which
re-sends and stores them). An answer over MAX_RESULT_CHARACTERS (as JSON)
is now refused, and a list stops at MAX_LISTED_ITEMS entries."""

from types import SimpleNamespace
from typing import Any, List

import pytest

from zephyrex.extensions.ExternalErrors import PermanentExternalError
from zephyrex.extensions.mcp_client.EXT_MCPClient import (
    MAX_LISTED_ITEMS,
    MAX_RESULT_CHARACTERS,
    AbstractMCPServerProvider,
    call_result,
    within_bounds,
)


class Item:
    def __init__(self, text: str) -> None:
        self.text = text

    def model_dump(self, **_: Any) -> Any:
        return {"type": "text", "text": self.text}


def test_a_large_tool_result_is_refused():
    result = SimpleNamespace(
        is_error=False,
        content=[Item("x" * (MAX_RESULT_CHARACTERS + 1))],
        structured_content=None,
    )
    with pytest.raises(PermanentExternalError, match="characters"):
        within_bounds(call_result(result))


def test_a_result_within_the_bound_is_kept():
    result = SimpleNamespace(
        is_error=False, content=[Item("small")], structured_content={"a": 1}
    )
    kept = call_result(result)
    assert within_bounds(kept) is kept


async def test_a_list_stops_at_its_bound(monkeypatch):
    class Endless:
        async def list_tools(self, cursor: Any = None) -> Any:
            return SimpleNamespace(tools=list(range(500)), next_cursor="more")

    async def session(cls: Any, instance: Any, use: Any) -> Any:
        return await use(Endless())

    monkeypatch.setattr(AbstractMCPServerProvider, "session", classmethod(session))
    found: List[Any] = await AbstractMCPServerProvider.pages(
        None, "list_tools", "tools"
    )
    assert len(found) == MAX_LISTED_ITEMS

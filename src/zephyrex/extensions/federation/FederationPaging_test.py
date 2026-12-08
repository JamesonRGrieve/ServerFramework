# SPDX-License-Identifier: AGPL-3.0-or-later
"""A lifted GraphQL list answers the page asked for: by the upstream's own
paging arguments where its list field declares them, and cut to the page
here whatever the upstream sends. It used to send every row for any page."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, cast

from pydantic import BaseModel

from zephyrex.extensions.federation.BLL_Federation_Bootstrap import (
    _paging_arguments,
    _synthesize_gql_external_model,
)
from zephyrex.extensions.federation.BLL_Federation_GQL import ingest_apollo_sdl

ROWS = [{"id": str(n), "name": f"u{n}"} for n in range(10)]


class User(BaseModel):
    id: str
    name: Optional[str] = None


class _Upstream:
    """Answers every list with all ten rows, or the page its arguments ask
    for when it pages; records what was asked."""

    def __init__(self, pages: bool) -> None:
        self.pages = pages
        self.sent: List[Dict[str, Any]] = []

    def send_sync(self, **call: Any) -> Any:
        self.sent.append(call)
        rows = ROWS
        variables = call.get("variables") or {}
        if self.pages:
            start = variables.get("offset", 0)
            rows = rows[start : start + variables.get("limit", len(rows))]
        return {"data": {"users": rows}}


def _model(upstream: _Upstream, paging: Dict[str, Any]) -> Any:
    return _synthesize_gql_external_model(
        type_name="User",
        model_cls=User,
        transport=cast(Any, upstream),
        paging=paging,
    )


def test_an_upstream_that_cannot_page_is_cut_to_the_page_here() -> None:
    upstream = _Upstream(pages=False)
    rows = _model(upstream, {}).list_via_provider(None, limit=3, offset=2)
    assert [row["id"] for row in rows] == ["2", "3", "4"]


def test_an_upstream_that_pages_is_asked_for_the_page() -> None:
    upstream = _Upstream(pages=True)
    paging = _paging_arguments(
        ingest_apollo_sdl(
            "type User { id: ID! name: String }\n"
            "type Query { users(limit: Int, offset: Int): [User!]! }\n"
        ),
        "users",
    )
    assert paging == {"limit": ("limit", "Int"), "offset": ("offset", "Int")}
    rows = _model(upstream, paging).list_via_provider(None, limit=3, offset=2)
    assert [row["id"] for row in rows] == ["2", "3", "4"]
    (call,) = upstream.sent
    assert call["variables"] == {"limit": 3, "offset": 2}
    assert "users(limit: $limit, offset: $offset)" in call["query"]


def test_first_and_skip_are_paging_arguments_too() -> None:
    paging = _paging_arguments(
        ingest_apollo_sdl(
            "type User { id: ID! }\n"
            "type Query { users(first: Int!, skip: Int): [User!]! }\n"
        ),
        "users",
    )
    assert paging == {"limit": ("first", "Int!"), "offset": ("skip", "Int")}


def test_a_size_without_an_offset_asks_for_the_skipped_rows_too() -> None:
    upstream = _Upstream(pages=True)
    rows = _model(upstream, {"limit": ("limit", "Int")}).list_via_provider(
        None, limit=3, offset=2
    )
    assert [row["id"] for row in rows] == ["2", "3", "4"]
    assert upstream.sent[0]["variables"] == {"limit": 5}

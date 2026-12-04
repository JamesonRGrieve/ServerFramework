# SPDX-License-Identifier: AGPL-3.0-or-later
"""The list route pages by cursor: ``cursor=`` starts at the first row, each
page answers ``pagination.next_cursor`` until the last. Offset pages rescanned
every earlier row behind the permission filter and counted them all again
(rpg-ai dev: 20 s a page at offset 2400)."""

from typing import Any, Dict, List

from zephyrex.endpoints.TeamMembers_visibility_regression_test import (
    _headers,
    _team_over_rest,
)


def _page(server: Any, user: Any, query: str) -> Any:
    return server.get(f"/v1/team?{query}", headers=_headers(user))


def test_cursor_pages_cover_every_row_once_in_id_order(server):
    from conftest import create_user

    ada = create_user(server)
    made = {_team_over_rest(server, ada) for _ in range(5)}

    seen: List[str] = []
    query = "cursor=&limit=2"
    pages = 0
    while True:
        response = _page(server, ada, query)
        assert response.status_code == 200, response.text
        body: Dict[str, Any] = response.json()
        rows = body["teams"]
        meta = body["pagination"]
        assert len(rows) <= 2 and meta["total"] is None
        seen.extend(str(row["id"]) for row in rows)
        pages += 1
        if not meta["has_more"]:
            assert meta["next_cursor"] is None
            break
        assert meta["next_cursor"] == seen[-1]
        query = f"cursor={meta['next_cursor']}&limit=2"
        assert pages < 20

    assert made <= set(seen)
    assert len(seen) == len(set(seen))
    assert seen == sorted(seen)
    assert pages >= 3


def test_a_cursor_with_an_offset_or_another_sort_is_refused(server):
    from conftest import create_user

    ada = create_user(server)
    for query in (
        "cursor=&offset=10",
        "cursor=&page=2&page_size=5",
        "cursor=&sort_by=name",
        "cursor=&sort_order=desc",
    ):
        assert _page(server, ada, query).status_code == 400, query


def test_offset_paging_is_unchanged(server):
    from conftest import create_user

    ada = create_user(server)
    _team_over_rest(server, ada)
    response = _page(server, ada, "offset=0&limit=50")
    assert response.status_code == 200, response.text
    meta = response.json()["pagination"]
    assert meta["total"] is not None and "next_cursor" not in meta


def test_a_manager_that_reorders_its_list_still_pages_by_id():
    """rpg-ai's chat lines come back sorted by created_at: the page was cut
    and its cursor taken from that order, so a later line with a low uuid
    fell behind the cursor and never showed (rpg-ai dev, 2026-12-04)."""
    import uuid

    from zephyrex.pydantic2.fastapi.routes import _keyset_window

    ids = sorted(str(uuid.uuid4()) for _ in range(5))
    # Display order puts the lowest id last (created last, sorts low).
    rows = [{"id": i} for i in ids[1:]] + [{"id": ids[0]}]

    page, cursor = _keyset_window(rows, 4)

    assert {row["id"] for row in page} == set(ids[:4])  # the lowest four ids
    assert [row["id"] for row in page] == [i for i in ids[1:4]] + [ids[0]]
    assert cursor == ids[3]  # nothing below it is left unsent


def test_a_short_page_has_no_cursor():
    from zephyrex.pydantic2.fastapi.routes import _keyset_window

    rows = [{"id": 3}, {"id": 1}]
    assert _keyset_window(rows, 2) == (rows, None)
    assert _keyset_window([{"id": 10}, {"id": 9}, {"id": 2}], 2)[1] == "9"

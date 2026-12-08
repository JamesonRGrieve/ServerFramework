# SPDX-License-Identifier: AGPL-3.0-or-later
"""A change to a list's titles or members names what the client read.

A want, a watched mark and a title's removal name the title (its
``updated_at``, which every want toggle moves); taking someone off names the
list (which adding or taking off a member moves). A stale If-Match is 412
with the record as it stands, and nothing is written: a stale "want" no
longer flips someone's newer choice. Without an If-Match the action applies
as before."""

from typing import Any, Dict, Optional

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.media.BLL_Media_test import CATALOGUE, acquainted
from zephyrex.extensions.media.EXT_Media import EXT_Media
from zephyrex.testing.factories import create_user

# A version no record has: the client read it long ago.
STALE = '"2000-01-01T00:00:00"'


def _headers(user: Any, if_match: Optional[str] = None) -> Dict[str, str]:
    headers = {"Authorization": f"Bearer {user.jwt}"}
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


class TestAStaleWatchListWritesNothing(ExtensionServerMixin):
    extension_class = EXT_Media

    @pytest.fixture(autouse=True)
    def catalogue(self, monkeypatch):
        async def info(media: str) -> Dict[str, Any]:
            return CATALOGUE[media]

        monkeypatch.setattr(EXT_Media, "get_media_info", info)

    def _shared_list(self, server: Any) -> Dict[str, Any]:
        """A keeper's list shared with alex, with a title alex added."""
        keeper, alex = create_user(server), create_user(server)
        acquainted(server, keeper, alex)
        made = server.post(
            "/v1/watch-lists", json={"name": "Films"}, headers=_headers(keeper)
        )
        assert made.status_code == 200, made.text
        list_id = made.json()["id"]
        shared = server.post(
            f"/v1/watch-lists/{list_id}/members",
            json={"user_id": alex.id},
            headers=_headers(keeper),
        )
        assert shared.status_code == 200, shared.text
        added = server.post(
            f"/v1/watch-lists/{list_id}/titles",
            json={"media_id": "tmdb:movie:603"},
            headers=_headers(alex),
        )
        assert added.status_code == 200, added.text
        return {
            "keeper": keeper,
            "alex": alex,
            "list_id": list_id,
            "title": added.json(),
        }

    def _list(self, server: Any, user: Any, list_id: str) -> Dict[str, Any]:
        mine = server.get("/v1/watch-lists/mine", headers=_headers(user))
        assert mine.status_code == 200, mine.text
        (found,) = [w for w in mine.json()["lists"] if w["id"] == list_id]
        return dict(found)

    def test_a_stale_title_action_writes_nothing(self, server):
        made = self._shared_list(server)
        alex, title_id = made["alex"], made["title"]["title_id"]
        for action, body in (
            ("want", {"want": False}),
            ("watched", {"watched": True}),
            ("remove", {}),
        ):
            stale = server.post(
                f"/v1/watch-lists/titles/{title_id}/{action}",
                json=body,
                headers=_headers(alex, STALE),
            )
            assert stale.status_code == 412, (action, stale.text)
            assert stale.json()["current"]["title_id"] == title_id
        (title,) = self._list(server, alex, made["list_id"])["titles"]
        assert title["wanted_by"] == [alex.id]
        assert title["watched_on"] is None

    def test_a_want_names_the_title_and_moves_it(self, server):
        made = self._shared_list(server)
        alex, title = made["alex"], made["title"]
        unwanted = server.post(
            f"/v1/watch-lists/titles/{title['title_id']}/want",
            json={"want": False},
            headers=_headers(alex, f'"{title["updated_at"]}"'),
        )
        assert unwanted.status_code == 200, unwanted.text
        assert unwanted.json()["wanted_by"] == []
        assert unwanted.json()["updated_at"] != title["updated_at"]
        # The version alex read before their own toggle is stale now.
        again = server.post(
            f"/v1/watch-lists/titles/{title['title_id']}/want",
            json={"want": True},
            headers=_headers(alex, f'"{title["updated_at"]}"'),
        )
        assert again.status_code == 412, again.text

    def test_a_stale_view_takes_no_one_off(self, server):
        made = self._shared_list(server)
        keeper, alex, list_id = made["keeper"], made["alex"], made["list_id"]
        stale = server.post(
            f"/v1/watch-lists/{list_id}/members/{alex.id}/remove",
            json={},
            headers=_headers(keeper, STALE),
        )
        assert stale.status_code == 412, stale.text
        assert alex.id in self._list(server, keeper, list_id)["member_ids"]

    def test_a_member_change_moves_the_list(self, server):
        made = self._shared_list(server)
        keeper, alex, list_id = made["keeper"], made["alex"], made["list_id"]
        before = self._list(server, keeper, list_id)
        taken_off = server.post(
            f"/v1/watch-lists/{list_id}/members/{alex.id}/remove",
            json={},
            headers=_headers(keeper, f'"{before["updated_at"]}"'),
        )
        assert taken_off.status_code == 200, taken_off.text
        assert taken_off.json()["member_ids"] == []
        assert taken_off.json()["updated_at"] != before["updated_at"]

    def test_without_if_match_an_action_applies(self, server):
        made = self._shared_list(server)
        watched = server.post(
            f"/v1/watch-lists/titles/{made['title']['title_id']}/watched",
            json={"watched": True},
            headers=_headers(made["alex"]),
        )
        assert watched.status_code == 200, watched.text

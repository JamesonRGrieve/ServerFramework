# SPDX-License-Identifier: AGPL-3.0-or-later
"""Books over the API and through the abilities: chapters keep their own
word count, export downloads each format, another user sees nothing, and
an ability acts as the user it names (the same rows the API shows them).
The old extension kept books in process memory and lost them."""

from typing import Any, Dict

import pytest
from fastapi import HTTPException

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.book.EXT_Book import EXT_Book
from zephyrex.pydantic2.registry import ModelRegistry
from zephyrex.testing.AbilityProbes import assert_abilities_flat
from zephyrex.testing.factories import if_match_of
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


def auth(user) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _probe_export(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/book/{context.entity['id']}/export", headers=context.headers
    )


# Query probes (zephyrex.testing.QueryProbes).
QUERY_PROBES = {"BookManager.export_route": _probe_export}


class TestBooks(ExtensionServerMixin):
    extension_class = EXT_Book

    @pytest.fixture
    def book(self, server, admin_a) -> Dict[str, Any]:
        response = server.post(
            "/v1/book",
            json={"book": {"title": "Notes on the Engine", "author": "Ada"}},
            headers=auth(admin_a),
        )
        assert response.status_code == 201, response.text
        created: Dict[str, Any] = response.json()["book"]
        return created

    @pytest.fixture
    def attached(self, server, monkeypatch) -> None:
        """Abilities resolve the running app: this test server's."""
        registry = server.app.state.model_registry
        monkeypatch.setattr(
            ModelRegistry, "attached", classmethod(lambda cls: registry)
        )

    def _chapter(self, server, user, book_id: str, position: int, content: str):
        response = server.post(
            "/v1/book_chapter",
            json={
                "book_chapter": {
                    "book_id": book_id,
                    "title": f"Chapter {position}",
                    "content": content,
                    "position": position,
                }
            },
            headers=auth(user),
        )
        assert response.status_code == 201, response.text
        return response.json()["book_chapter"]

    async def test_ability_probes_flat_with_unrelated_data(
        self, server, admin_a, book, attached
    ):
        me, read = admin_a.id, book["id"]
        chapter = await EXT_Book.add_chapter(me, read, "One", "some words")
        # Written to by the probes, so what they read does not change.
        written = (await EXT_Book.create_book(me, "Drafts"))["id"]

        async def create_and_delete_book():
            made = await EXT_Book.create_book(me, "Gone")
            await EXT_Book.add_chapter(me, made["id"], "One", position=1)
            await EXT_Book.delete_book(me, made["id"])

        async def add_and_delete_chapter():
            made = await EXT_Book.add_chapter(me, written, "Gone")
            await EXT_Book.delete_chapter(me, made["id"])

        manager = server.app.state.model_registry.database_manager
        await assert_abilities_flat(
            {
                "book.create_book": lambda: EXT_Book.create_book(me, "Another"),
                "book.update_book": lambda: EXT_Book.update_book(
                    me, read, description="Changed"
                ),
                "book.delete_book": lambda: create_and_delete_book(),
                "book.get_book": lambda: EXT_Book.get_book(me, read),
                "book.add_chapter": lambda: add_and_delete_chapter(),
                "book.delete_chapter": lambda: add_and_delete_chapter(),
                "book.update_chapter": lambda: EXT_Book.update_chapter(
                    me, chapter["id"], content="other words"
                ),
                "book.export_book": lambda: EXT_Book.export_book(me, read),
            },
            manager.engine,
            extension_tables(manager.Base.metadata, "book"),
        )

    def test_a_word_count_sent_by_a_client_is_replaced(self, server, admin_a, book):
        response = server.post(
            "/v1/book_chapter",
            json={
                "book_chapter": {
                    "book_id": book["id"],
                    "title": "Padded",
                    "content": "two words",
                    "position": 1,
                    "word_count": 999,
                }
            },
            headers=auth(admin_a),
        )
        assert response.status_code == 201, response.text
        chapter = response.json()["book_chapter"]
        assert chapter["word_count"] == 2
        updated = server.put(
            f"/v1/book_chapter/{chapter['id']}",
            json={"book_chapter": {"word_count": 999}},
            headers={**auth(admin_a), **if_match_of(chapter)},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["book_chapter"]["word_count"] == 2

    def test_a_chapter_counts_its_own_words(self, server, admin_a, book):
        chapter = self._chapter(server, admin_a, book["id"], 1, "one two three")
        assert chapter["word_count"] == 3
        updated = server.put(
            f"/v1/book_chapter/{chapter['id']}",
            json={"book_chapter": {"content": "just two"}},
            headers={**auth(admin_a), **if_match_of(chapter)},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["book_chapter"]["word_count"] == 2

    @pytest.mark.parametrize(
        "format, media_type",
        [
            ("markdown", "text/markdown"),
            ("html", "text/html"),
            ("epub", "application/epub+zip"),
        ],
    )
    def test_export(self, server, admin_a, book, format, media_type):
        self._chapter(server, admin_a, book["id"], 2, "Second.")
        self._chapter(server, admin_a, book["id"], 1, "First.")
        response = server.get(
            f"/v1/book/{book['id']}/export",
            params={"format": format},
            headers=auth(admin_a),
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith(media_type)
        assert "attachment" in response.headers["content-disposition"]
        if format == "markdown":
            text = response.text
            assert text.index("First.") < text.index("Second.")

    def test_export_downloads_with_the_session_cookie(self, server, admin_a, book):
        """A browser's plain link sends the session cookie, not a header."""
        from zephyrex.lib.SessionCookies import SESSION_COOKIE

        response = server.get(
            f"/v1/book/{book['id']}/export",
            params={"format": "html"},
            headers={"Cookie": f"{SESSION_COOKIE}={admin_a.jwt}"},
        )
        assert response.status_code == 200, response.text
        assert "attachment" in response.headers["content-disposition"]

    def test_an_unknown_export_format(self, server, admin_a, book):
        response = server.get(
            f"/v1/book/{book['id']}/export",
            params={"format": "docx"},
            headers=auth(admin_a),
        )
        assert response.status_code == 422

    def test_another_user_sees_nothing(self, server, admin_a, admin_b, book):
        assert (
            server.get(f"/v1/book/{book['id']}", headers=auth(admin_b)).status_code
            == 404
        )
        assert (
            server.get(
                f"/v1/book/{book['id']}/export", headers=auth(admin_b)
            ).status_code
            == 404
        )

    async def test_abilities_act_as_the_named_user(
        self, server, admin_a, admin_b, attached
    ):
        created = await EXT_Book.create_book(admin_a.id, "Written by an agent")
        await EXT_Book.add_chapter(admin_a.id, created["id"], "Opening", "Once upon")
        await EXT_Book.add_chapter(admin_a.id, created["id"], "Middle", "a time")
        book = await EXT_Book.get_book(admin_a.id, created["id"])
        assert [c["position"] for c in book["chapters"]] == [1, 2]
        assert book["word_count"] == 4

        # The user sees the agent's book through the API...
        seen = server.get(f"/v1/book/{created['id']}", headers=auth(admin_a))
        assert seen.status_code == 200, seen.text
        # ...and another user's agent cannot reach it.
        with pytest.raises(HTTPException) as raised:
            await EXT_Book.get_book(admin_b.id, created["id"])
        assert raised.value.status_code == 404

        exported = await EXT_Book.export_book(admin_a.id, created["id"], "epub")
        assert exported["filename"].endswith(".epub") and exported["content_base64"]

        await EXT_Book.delete_book(admin_a.id, created["id"])
        gone = server.get(f"/v1/book/{created['id']}", headers=auth(admin_a))
        assert gone.status_code == 404

    async def test_an_ability_needs_a_requester(self, attached):
        with pytest.raises(HTTPException) as raised:
            await EXT_Book.create_book("", "Nobody's book")
        assert raised.value.status_code == 400

    def test_query_probes_flat_with_unrelated_data(self, server, admin_a, book):
        """A book's export reads its own chapters, however many other books
        their owner has."""
        self._chapter(server, admin_a, book["id"], 1, "Once upon a time")
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        database = server.app.state.model_registry.database_manager
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=book,
                headers=auth(admin_a),
            ),
            database.engine,
            extension_tables(database.Base.metadata, "book"),
        )

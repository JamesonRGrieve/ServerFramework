# SPDX-License-Identifier: AGPL-3.0-or-later
"""A conversation's files: every content one has had, what changed between
two, and the files in their folders."""

from typing import Any, Dict, List, Optional

import pytest
from sqlalchemy import select

from zephyrex.extensions.conversations import ArtifactFiles
from zephyrex.extensions.conversations.ArtifactFiles import (
    MAX_DEPTH,
    StoredFile,
    difference,
    tree,
)
from zephyrex.extensions.conversations.BLL_ArtifactVersions import (
    ArtifactVersionModel,
)
from zephyrex.extensions.conversations.BLL_Conversations import (
    ArtifactManager,
    ConversationManager,
)
from zephyrex.extensions.conversations.Conversations_access_test import (
    AcquaintedServer,
    auth,
)
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables
from zephyrex.testing.factories import if_match_of

VERSIONS = "/v1/artifact-version"


class TestDifference:
    def test_a_change_is_shown_with_the_lines_around_it(self) -> None:
        old = [f"line {n}" for n in range(1, 101)]
        new = [*old[:49], "changed", *old[50:]]
        shown = difference("\n".join(old), "\n".join(new))
        assert (shown.added, shown.removed, len(shown.hunks)) == (1, 1, 1)
        hunk = shown.hunks[0]
        assert (hunk.old_start, hunk.new_start) == (47, 47)
        assert hunk.lines == [
            " line 47",
            " line 48",
            " line 49",
            "-line 50",
            "+changed",
            " line 51",
            " line 52",
            " line 53",
        ]

    def test_changes_far_apart_are_apart(self) -> None:
        old = [f"line {n}" for n in range(1, 101)]
        new = ["first", *old[:80], *old[81:]]
        shown = difference("\n".join(old), "\n".join(new))
        assert (shown.added, shown.removed) == (1, 1)
        assert [(h.old_start, h.new_start) for h in shown.hunks] == [(1, 1), (78, 79)]

    def test_the_same_and_the_empty(self) -> None:
        assert difference("a\nb", "a\nb").hunks == []
        assert difference("", "").hunks == []
        assert difference("", "a\nb").hunks[0].lines == ["+a", "+b"]
        assert difference("a\nb", "").removed == 2

    def test_a_change_too_large_to_compare_is_given_whole(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ArtifactFiles, "MAX_COMPARED", 5)
        old = ["same", *(f"old {n}" for n in range(9)), "end"]
        new = ["same", *(f"new {n}" for n in range(8)), "end"]
        shown = difference("\n".join(old), "\n".join(new))
        assert (shown.added, shown.removed) == (8, 9)
        lines = shown.hunks[0].lines
        assert (lines[0], lines[1], lines[-1]) == (" same", "-old 0", " end")


def rows(*paths: str) -> List[Any]:
    files = [StoredFile(id=path, relative_path=path) for path in paths]
    return [(entry.depth, entry.kind, entry.name) for entry in tree(files)]


class TestTree:
    def test_folders_come_first_and_once(self) -> None:
        assert rows("readme.md", "src/b.py", "src/lib/c.py", "src/A.py") == [
            (0, "folder", "src"),
            (1, "folder", "lib"),
            (2, "file", "c.py"),
            (1, "file", "A.py"),
            (1, "file", "b.py"),
            (0, "file", "readme.md"),
        ]

    def test_a_path_is_only_shown(self) -> None:
        assert rows("../../etc//./passwd") == [
            (0, "folder", "etc"),
            (1, "file", "passwd"),
        ]
        assert rows("..") == [(0, "file", "(no name)")]

    def test_folders_nest_only_so_deep(self) -> None:
        shown = rows("a/" * 5000 + "b")
        assert len(shown) == MAX_DEPTH + 1


class TestArtifactVersions(AcquaintedServer):
    def _artifacts(self, server: Any, user: Any) -> ArtifactManager:
        return ArtifactManager(
            requester_id=user.id, model_registry=server.app.state.model_registry
        )

    @pytest.fixture
    def chat(self, server, admin_a, user_b) -> Any:
        """admin_a's conversation, with user_b in it."""
        manager = ConversationManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        )
        made = manager.create(name="Code", is_group_chat=True)
        manager.add_participant(made.id, user_b.id)
        return made

    def _file(self, server: Any, user: Any, chat: Any, **fields: Any) -> Any:
        path = fields.pop("relative_path", "src/tea.py")
        return self._artifacts(server, user).create(
            conversation_id=chat.id,
            name=path,
            relative_path=path,
            hosted_path=f"/files/{path}",
            **fields,
        )

    def _versions(self, server: Any, user: Any, artifact: Any) -> List[Dict[str, Any]]:
        response = server.get(
            VERSIONS, params={"artifact_id": artifact.id}, headers=auth(user)
        )
        assert response.status_code == 200, response.text
        listed: List[Dict[str, Any]] = response.json()["artifact_versions"]
        return sorted(listed, key=lambda version: version["number"])

    def _difference(
        self, server: Any, user: Any, version_id: str, since: Optional[int] = None
    ) -> Any:
        return server.get(
            f"{VERSIONS}/{version_id}/difference",
            params={} if since is None else {"since": since},
            headers=auth(user),
        )

    def test_each_content_is_kept_with_whose_it_was(
        self, server, admin_a, user_b, chat
    ):
        made = self._file(server, admin_a, chat, content="one")
        self._artifacts(server, user_b).update(made.id, content="one\ntwo")
        # Neither a new name nor the same content again is a new version.
        self._artifacts(server, admin_a).update(made.id, name="Tea")
        self._artifacts(server, admin_a).update(made.id, content="one\ntwo")
        kept = self._versions(server, user_b, made)
        assert [(v["number"], v["content"], v["user_id"]) for v in kept] == [
            (1, "one", admin_a.id),
            (2, "one\ntwo", user_b.id),
        ]

    def test_what_changed(self, server, admin_a, user_b, chat):
        made = self._file(server, admin_a, chat, content="one")
        artifacts = self._artifacts(server, admin_a)
        artifacts.update(made.id, content="one\ntwo")
        artifacts.update(made.id, content="two")
        first, _, third = self._versions(server, admin_a, made)
        shown = self._difference(server, user_b, third["id"])
        assert shown.status_code == 200, shown.text
        assert (shown.json()["number"], shown.json()["since"]) == (3, 2)
        assert shown.json()["hunks"][0]["lines"] == ["-one", " two"]
        shown = self._difference(server, user_b, third["id"], since=1).json()
        assert shown["hunks"][0]["lines"] == ["-one", "+two"]
        shown = self._difference(server, user_b, first["id"]).json()
        assert (shown["since"], shown["added"]) == (None, 1)
        assert self._difference(server, user_b, third["id"], since=9).status_code == 422

    def test_a_file_from_before_versions_keeps_what_it_held(
        self, server, admin_a, user_b, chat
    ):
        made = self._file(server, admin_a, chat, content="old")
        registry = server.app.state.model_registry
        self._purge(registry, made.id)
        self._artifacts(server, user_b).update(made.id, content="new")
        kept = self._versions(server, admin_a, made)
        assert [(v["number"], v["content"], v["user_id"]) for v in kept] == [
            (1, "old", admin_a.id),
            (2, "new", user_b.id),
        ]

    @staticmethod
    def _purge(registry: Any, artifact_id: str) -> None:
        table = ArtifactVersionModel.DB(registry.DB.manager.Base)
        with registry.DB.manager._get_db_session() as session:
            session.query(table).filter(table.artifact_id == artifact_id).delete()
            session.commit()

    def test_a_version_that_cannot_be_kept_undoes_the_change(
        self, server, admin_a, chat, monkeypatch
    ):
        from zephyrex.extensions.conversations import BLL_ArtifactVersions

        made = self._file(server, admin_a, chat, content="one")

        def full(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("The disk is full")

        monkeypatch.setattr(BLL_ArtifactVersions, "keep_version", full)
        artifacts = self._artifacts(server, admin_a)
        with pytest.raises(RuntimeError, match="disk is full"):
            artifacts.update(made.id, content="two")
        assert artifacts.get(id=made.id).content == "one"

    def test_encrypted_versions_are_kept_but_not_compared(self, server, admin_a, chat):
        made = self._file(server, admin_a, chat, content="x1", encrypted=True)
        self._artifacts(server, admin_a).update(made.id, content="x2")
        versions = self._versions(server, admin_a, made)
        assert [v["encrypted"] for v in versions] == [True, True]
        refused = self._difference(server, admin_a, versions[1]["id"])
        assert refused.status_code == 422, refused.text

    def test_a_stranger_reads_none_and_nobody_writes_one(
        self, server, admin_a, admin_b, chat
    ):
        made = self._file(server, admin_a, chat, content="one")
        version = self._versions(server, admin_a, made)[0]
        assert self._versions(server, admin_b, made) == []
        refused = self._difference(server, admin_b, version["id"])
        assert refused.status_code in (403, 404), refused.text
        forged = {"artifact_id": made.id, "number": 2, "content": "forged"}
        response = server.post(
            VERSIONS, json={"artifact_version": forged}, headers=auth(admin_a)
        )
        assert response.status_code in (404, 405), response.text
        assert len(self._versions(server, admin_a, made)) == 1

    def _delete(self, server: Any, user: Any, version: Dict[str, Any]) -> int:
        response = server.delete(
            f"{VERSIONS}/{version['id']}",
            headers={**auth(user), **if_match_of(version)},
        )
        status: int = response.status_code
        return status

    def _stored(self, server: Any, version_id: str) -> Any:
        """A version's text as the table holds it, deleted or not."""
        registry = server.app.state.model_registry
        table = ArtifactVersionModel.DB(registry.DB.manager.Base).__table__
        with registry.DB.manager._get_db_session() as session:
            return session.execute(
                select(table.c.content).where(table.c.id == version_id)
            ).scalar()

    def test_a_deleted_version_is_wiped(self, server, admin_a, user_b, chat):
        made = self._file(server, admin_a, chat, content="tea")
        artifacts = self._artifacts(server, user_b)
        artifacts.update(made.id, content="password=hunter2")
        artifacts.update(made.id, content="tea\nmilk")
        first, secret, newest = self._versions(server, user_b, made)
        # user_b wrote the second and third, admin_a the first.
        assert self._delete(server, user_b, first) == 403
        assert self._delete(server, user_b, newest) == 409
        assert self._delete(server, user_b, secret) == 204
        assert self._stored(server, secret["id"]) == ""
        assert [v["number"] for v in self._versions(server, admin_a, made)] == [1, 3]
        shown = self._difference(server, admin_a, newest["id"]).json()
        assert (shown["since"], shown["added"], shown["removed"]) == (1, 1, 0)
        assert self._difference(server, admin_a, newest["id"], 2).status_code == 422
        artifacts.update(made.id, content="tea")
        numbers = [v["number"] for v in self._versions(server, admin_a, made)]
        assert numbers == [1, 3, 4]

    def test_a_files_owner_deletes_anyones_version(
        self, server, admin_a, admin_b, user_b, chat
    ):
        made = self._file(server, admin_a, chat, content="one")
        artifacts = self._artifacts(server, user_b)
        artifacts.update(made.id, content="two")
        artifacts.update(made.id, content="three")
        _, second, _ = self._versions(server, admin_a, made)
        assert self._delete(server, admin_b, second) in (403, 404)
        assert self._delete(server, admin_a, second) == 204

    def test_who_left_deletes_nothing(self, server, admin_a, user_b, chat):
        made = self._file(server, admin_a, chat, content="one")
        artifacts = self._artifacts(server, user_b)
        artifacts.update(made.id, content="two")
        artifacts.update(made.id, content="three")
        _, second, _ = self._versions(server, admin_a, made)
        ConversationManager(
            requester_id=admin_a.id, model_registry=server.app.state.model_registry
        ).remove_participant(chat.id, user_b.id)
        assert self._delete(server, user_b, second) in (403, 404)
        assert self._stored(server, second["id"]) == "two"

    def test_the_files_in_their_folders(self, server, admin_a, admin_b, user_b, chat):
        made = self._file(server, admin_a, chat, content="tea", file_size=3)
        self._file(server, user_b, chat, relative_path="notes.txt")
        url = f"/v1/conversation/{chat.id}/files"
        shown = server.get(url, headers=auth(user_b))
        assert shown.status_code == 200, shown.text
        assert shown.json()["more"] is False
        entries = shown.json()["entries"]
        assert [entry["path"] for entry in entries] == [
            "src",
            "src/tea.py",
            "notes.txt",
        ]
        assert entries[1]["artifact_id"] == made.id
        assert entries[1]["file_size"] == 3
        assert "content" not in entries[1]
        refused = server.get(url, headers=auth(admin_b))
        assert refused.status_code in (403, 404), refused.text

    def test_query_probes_flat_with_unrelated_data(self, server, admin_a, chat):
        routes = [r for r in iter_custom_routes(server.app) if r.key in QUERY_PROBES]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        made = self._file(server, admin_a, chat, content="one")
        self._artifacts(server, admin_a).update(made.id, content="two")
        context = ProbeContext(
            server=server,
            user=admin_a,
            team=None,
            entity=None,
            headers=auth(admin_a),
        )
        context.extra.update(
            conversation_id=chat.id,
            version_id=self._versions(server, admin_a, made)[1]["id"],
        )
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            context,
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "conversations"),
        )


def _probe_difference(context: ProbeContext) -> Any:
    return context.server.get(
        f"{VERSIONS}/{context.extra['version_id']}/difference",
        headers=context.headers,
    )


def _probe_files(context: ProbeContext) -> Any:
    return context.server.get(
        f"/v1/conversation/{context.extra['conversation_id']}/files",
        headers=context.headers,
    )


QUERY_PROBES = {
    "ArtifactVersionManager.difference_route": _probe_difference,
    "ConversationManager.files_route": _probe_files,
}

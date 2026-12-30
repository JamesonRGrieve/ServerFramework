# SPDX-License-Identifier: AGPL-3.0-or-later
"""Previews, encrypted uploads and files in a chat.

What a preview is made of (``make_preview``), and against a real server: a
picture's preview reads wherever the picture does, a file stored encrypted
is unreadable in the store and whole to its readers, and never falls back
to plain storage."""

import hashlib
import io
import uuid
from typing import Any, Dict, Tuple

import pytest
from PIL import Image

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.attachments import Previews
from zephyrex.extensions.attachments.EXT_Attachments import EXT_Attachments
from zephyrex.extensions.attachments.Previews import PREVIEW_SIDE, make_preview
from zephyrex.extensions.cloud.EXT_Cloud import EXT_Cloud
from zephyrex.lib.Environment import env
from zephyrex.testing.factories import add_user_to_team, create_team


def picture(
    kind: str = "PNG",
    size: Tuple[int, int] = (800, 400),
    mode: str = "RGB",
    **options: Any,
) -> bytes:
    made = io.BytesIO()
    Image.new(mode, size).save(made, kind, **options)
    return made.getvalue()


def opened(content: bytes) -> Image.Image:
    return Image.open(io.BytesIO(content))


class TestMakePreview:
    @pytest.mark.parametrize("kind", ["PNG", "JPEG", "WEBP", "GIF"])
    def test_each_kind_of_picture_gets_a_small_webp(self, kind: str) -> None:
        made = make_preview(f"image/{kind.lower()}", picture(kind))
        assert made is not None
        preview = opened(made)
        assert preview.format == "WEBP"
        assert preview.size == (PREVIEW_SIDE, PREVIEW_SIDE // 2)

    def test_a_small_picture_is_not_blown_up(self) -> None:
        made = make_preview("image/png", picture(size=(40, 20)))
        assert made is not None
        assert opened(made).size == (40, 20)

    def test_a_photo_is_turned_upright_and_loses_its_metadata(self) -> None:
        exif = Image.Exif()
        exif[0x0112] = 6  # Taken with the camera on its side.
        exif[0x010F] = "A camera"
        made = make_preview("image/jpeg", picture("JPEG", exif=exif))
        assert made is not None
        preview = opened(made)
        assert preview.size == (PREVIEW_SIDE // 2, PREVIEW_SIDE)
        assert not preview.getexif()

    def test_what_gets_no_preview(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert make_preview("application/pdf", b"%PDF-1.7") is None
        assert make_preview("image/png", b"\x89PNG\r\n\x1a\nbroken") is None
        # Opened only as what it was uploaded as.
        assert make_preview("image/png", picture("GIF")) is None
        monkeypatch.setattr(Previews, "MAX_PIXELS", 800 * 400 - 1)
        assert make_preview("image/png", picture()) is None


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class StoredFiles(ExtensionServerMixin):
    extension_class = EXT_Attachments

    @pytest.fixture(autouse=True)
    def store(self, monkeypatch: pytest.MonkeyPatch) -> Dict[str, bytes]:
        """The cloud extension's upload and download, kept in memory."""
        files: Dict[str, bytes] = {}

        async def upload_file(
            cls: Any, path: str, content: bytes, provider: Any = None
        ) -> Dict[str, Any]:
            files[path] = content
            return {"provider": "memory", "path": path}

        async def download_file(cls: Any, provider: str, path: str) -> bytes:
            return files[path]

        monkeypatch.setattr(EXT_Cloud, "upload_file", classmethod(upload_file))
        monkeypatch.setattr(EXT_Cloud, "download_file", classmethod(download_file))
        return files

    @staticmethod
    def _upload(server: Any, user: Any, content: bytes, **params: Any) -> Any:
        return server.post(
            "/v1/asset/upload",
            params={"name": "map.png", **params},
            content=content,
            headers={**auth(user), "Content-Type": "image/png"},
        )

    @staticmethod
    def _attach(server: Any, user: Any, asset_id: str, kind: str, id: str) -> Any:
        return server.post(
            "/v1/attachment",
            json={
                "attachment": {
                    "target_entity_type": kind,
                    "target_entity_id": id,
                    "asset_id": asset_id,
                    "role": "document",
                }
            },
            headers=auth(user),
        )

    @staticmethod
    def _read(server: Any, user: Any, asset_id: str, what: str, **params: Any) -> Any:
        return server.get(
            f"/v1/asset/{asset_id}/{what}", params=params, headers=auth(user)
        )


class TestPreviewsAndEncryption(StoredFiles):
    def test_a_preview_reads_wherever_its_picture_does(
        self, server: Any, admin_a: Any, admin_b: Any, user_b: Any
    ) -> None:
        asset = self._upload(server, admin_a, picture()).json()["asset"]
        assert asset["encrypted"] is False
        preview = self._read(server, admin_a, asset["id"], "preview")
        assert preview.status_code == 200, preview.text
        assert preview.headers["content-type"] == "image/webp"
        assert preview.headers["content-security-policy"] == "sandbox"
        assert opened(preview.content).size == (PREVIEW_SIDE, PREVIEW_SIDE // 2)

        assert self._read(server, user_b, asset["id"], "preview").status_code == 404
        team = create_team(server, admin_a.id, name=f"Table {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, user_b.id, team.id, env("USER_ROLE_ID"))
        attached = self._attach(server, admin_a, asset["id"], "team", team.id)
        assert attached.status_code == 201, attached.text
        assert self._read(server, user_b, asset["id"], "preview").status_code == 200
        assert self._read(server, admin_b, asset["id"], "preview").status_code == 404

    def test_a_picture_can_be_downloaded_instead_of_shown(
        self, server: Any, admin_a: Any
    ) -> None:
        asset = self._upload(server, admin_a, picture()).json()["asset"]
        shown = self._read(server, admin_a, asset["id"], "content")
        saved = self._read(server, admin_a, asset["id"], "content", download=True)
        assert shown.headers["content-disposition"].startswith("inline;")
        assert saved.headers["content-disposition"].startswith("attachment;")
        assert shown.content == saved.content == picture()

    def test_an_encrypted_file_is_unreadable_in_the_store(
        self, server: Any, admin_a: Any, store: Dict[str, bytes]
    ) -> None:
        content = picture()
        made = self._upload(server, admin_a, content, encrypted=True)
        assert made.status_code == 201, made.text
        asset = made.json()["asset"]
        assert asset["encrypted"] is True
        # Its own size, not the stored one: what the quota counts.
        assert asset["size"] == len(content)
        # The stored bytes' hash: the file's own would say which file it is.
        stored = hashlib.sha256(store[asset["path"]]).hexdigest()
        assert asset["sha256"] == stored != hashlib.sha256(content).hexdigest()
        # One object, no preview beside it, and nothing of the picture in it.
        assert list(store) == [asset["path"]]
        assert b"PNG" not in store[asset["path"]][:16]
        assert store[asset["path"]] != content
        read = self._read(server, admin_a, asset["id"], "content")
        assert read.content == content
        assert read.headers["cache-control"] == "private, no-store"
        assert self._read(server, admin_a, asset["id"], "preview").status_code == 404

    def test_without_a_key_an_encrypted_upload_is_refused_not_stored_plain(
        self,
        server: Any,
        admin_a: Any,
        store: Dict[str, bytes],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from zephyrex.lib import SecretEncryption

        kept = self._upload(server, admin_a, picture(), encrypted=True).json()["asset"]
        held = dict(store)
        monkeypatch.setattr(SecretEncryption, "_fernet", lambda: None)
        monkeypatch.setattr(
            SecretEncryption, "_plaintext_fallback_permitted", lambda: True
        )
        refused = self._upload(server, admin_a, picture(), encrypted=True)
        assert refused.status_code == 503, refused.text
        assert store == held
        assert self._read(server, admin_a, kept["id"], "content").status_code == 503

    def test_a_preview_that_cannot_be_stored_does_not_lose_the_file(
        self, server: Any, admin_a: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stored = EXT_Cloud.upload_file

        async def upload_file(
            cls: Any, path: str, content: bytes, provider: Any = None
        ) -> Any:
            if path.endswith("-preview"):
                raise RuntimeError("The store is full")
            return await stored(path=path, content=content, provider=provider)

        monkeypatch.setattr(EXT_Cloud, "upload_file", classmethod(upload_file))
        made = self._upload(server, admin_a, picture())
        assert made.status_code == 201, made.text
        asset_id = made.json()["asset"]["id"]
        assert self._read(server, admin_a, asset_id, "content").content == picture()
        assert self._read(server, admin_a, asset_id, "preview").status_code == 404


class TestFilesInAChat(StoredFiles):
    with_optional_extensions = ("conversations",)

    def test_a_messages_file_is_downloaded_by_the_chats_participants(
        self, server: Any, admin_a: Any, admin_b: Any, user_b: Any
    ) -> None:
        team = create_team(server, admin_a.id, name=f"Chat {uuid.uuid4().hex[:8]}")
        add_user_to_team(server, user_b.id, team.id, env("USER_ROLE_ID"))
        chat = server.post(
            "/v1/conversation",
            json={"conversation": {"name": "Plans", "is_group_chat": True}},
            headers=auth(admin_a),
        )
        assert chat.status_code == 201, chat.text
        chat_id = chat.json()["conversation"]["id"]
        added = server.post(
            f"/v1/conversation/{chat_id}/participants",
            json={"user_id": user_b.id},
            headers=auth(admin_a),
        )
        assert added.status_code == 200, added.text
        message = server.post(
            "/v1/message",
            json={"message": {"conversation_id": chat_id, "content": "The map"}},
            headers=auth(admin_a),
        )
        assert message.status_code == 201, message.text
        message_id = message.json()["message"]["id"]
        asset = self._upload(server, admin_a, picture()).json()["asset"]
        attached = self._attach(server, admin_a, asset["id"], "message", message_id)
        assert attached.status_code == 201, attached.text

        listed = server.get(
            "/v1/attachment/of",
            params={"target_entity_type": "message", "target_entity_id": message_id},
            headers=auth(user_b),
        )
        assert listed.status_code == 200, listed.text
        assert listed.json()["attachments"][0]["asset"] == {
            "name": "map.png",
            "content_type": "image/png",
            "size": len(picture()),
            "encrypted": False,
            "has_preview": True,
        }
        saved = self._read(server, user_b, asset["id"], "content", download=True)
        assert saved.content == picture()
        assert self._read(server, user_b, asset["id"], "preview").status_code == 200
        # admin_b isn't in the chat.
        assert self._read(server, admin_b, asset["id"], "content").status_code == 404

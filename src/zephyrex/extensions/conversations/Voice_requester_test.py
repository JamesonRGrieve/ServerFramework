# SPDX-License-Identifier: AGPL-3.0-or-later
"""A voice message's transcription is made for, and recorded against, the
user who posted it.

The voice route called ``EXT_AI.transcribe`` with no requester, so its
transcription was recorded against nobody on the server's own instance. It
now names the caller. The AI extension is replaced by a recorder that, like
the real ability, requires the requester."""

import base64
from typing import Any, Dict, List

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


class TestVoiceRequester(ExtensionServerMixin):
    extension_class = EXT_Conversations

    def test_the_poster_is_whom_the_transcription_is_for(
        self, server, admin_a, monkeypatch
    ):
        made_for: List[str] = []

        async def transcribe(
            audio_base64: str,
            filename: str = "audio.webm",
            language: Any = None,
            *,
            requester_id: str,
            **kwargs: Any,
        ) -> Dict[str, Any]:
            made_for.append(requester_id)
            return {"text": "hello from a recording", "model": "whisper-test"}

        monkeypatch.setattr(EXT_AI, "transcribe", transcribe)
        conversation = server.post(
            "/v1/conversation",
            json={"conversation": {"name": "Voice", "is_group_chat": True}},
            headers=auth(admin_a),
        )
        assert conversation.status_code == 201, conversation.text
        response = server.post(
            "/v1/message/voice",
            json={
                "conversation_id": conversation.json()["conversation"]["id"],
                "audio_base64": base64.b64encode(b"ID3 fake audio").decode(),
            },
            headers=auth(admin_a),
        )
        assert response.status_code in (200, 201), response.text
        assert made_for == [admin_a.id]

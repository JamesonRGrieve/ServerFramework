# SPDX-License-Identifier: AGPL-3.0-or-later
"""A voice message's transcription is made for, and recorded against, the
user who posted it.

The voice route called ``EXT_AI.transcribe`` with no requester, so its
transcription was recorded against nobody on the server's own instance. It
now names the caller. The AI extension is replaced by a recorder that, like
the real ability, requires the requester."""

import base64
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.ai.EXT_AI import EXT_AI
from zephyrex.extensions.conversations.EXT_Conversations import EXT_Conversations
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.WorldCopy import extension_tables


def auth(user: Any) -> Dict[str, str]:
    return {"Authorization": f"Bearer {user.jwt}"}


def _probe_voice(context: ProbeContext) -> Any:
    posted = context.server.post(
        "/v1/message/voice",
        json={
            "conversation_id": context.entity["id"],
            "audio_base64": base64.b64encode(b"ID3 fake audio").decode(),
        },
        headers=context.headers,
    )
    assert posted.status_code in (200, 201), posted.text
    return posted


QUERY_PROBES = {"MessageManager.voice_route": _probe_voice}


class TestVoiceRequester(ExtensionServerMixin):
    extension_class = EXT_Conversations

    @staticmethod
    def _conversation(server: Any, user: Any) -> Dict[str, Any]:
        made = server.post(
            "/v1/conversation",
            json={"conversation": {"name": "Voice", "is_group_chat": True}},
            headers=auth(user),
        )
        assert made.status_code == 201, made.text
        conversation: Dict[str, Any] = made.json()["conversation"]
        return conversation

    def test_query_probes_flat_with_unrelated_data(
        self, server: Any, admin_a: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A voice message is posted into one conversation, however many
        other conversations and messages there are (the conversation's own
        included: the copies keep their conversation)."""

        async def transcribe(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            return {"text": "a probed recording", "model": "whisper-test"}

        monkeypatch.setattr(EXT_AI, "transcribe", transcribe)
        routes = [
            route
            for route in iter_custom_routes(server.app)
            if route.key in QUERY_PROBES
        ]
        assert {route.key for route in routes} == set(QUERY_PROBES)
        registry = server.app.state.model_registry
        assert_probes_flat(
            routes,
            QUERY_PROBES,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=self._conversation(server, admin_a),
                headers=auth(admin_a),
            ),
            registry.database_manager.engine,
            extension_tables(registry.database_manager.Base.metadata, "conversations"),
        )

    def test_a_recording_is_posted_as_the_file_it_is(
        self, server: Any, admin_a: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        heard: List[Any] = []

        async def transcribe(
            audio_base64: str, filename: str = "", *args: Any, **kwargs: Any
        ) -> Dict[str, Any]:
            heard.append((base64.b64decode(audio_base64), filename))
            return {"text": "sent as a file", "model": "whisper-test"}

        monkeypatch.setattr(EXT_AI, "transcribe", transcribe)
        response = server.post(
            "/v1/message/voice",
            data={"conversation_id": self._conversation(server, admin_a)["id"]},
            files={"audio_base64": ("note.mp3", b"ID3 fake audio", "audio/mpeg")},
            headers=auth(admin_a),
        )
        assert response.status_code in (200, 201), response.text
        assert heard == [(b"ID3 fake audio", "note.mp3")]
        # A route with no file field still refuses the format.
        refused = server.post(
            "/v1/conversation", files={"name": ("n", b"x")}, headers=auth(admin_a)
        )
        assert refused.status_code == 415, refused.text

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

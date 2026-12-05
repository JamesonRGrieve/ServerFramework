# SPDX-License-Identifier: AGPL-3.0-or-later
"""Uploaded audio is bounded before it is decoded.

``audio_bytes`` decoded the whole base64 text and only then compared the
result with ``MAX_AUDIO_BYTES``, so an oversized upload cost its full
decode (and the memory for it) before it was refused. The encoded length
bounds the decoded one, so it is checked first."""

import base64

import pytest

from zephyrex.extensions.ai import EXT_AI as module
from zephyrex.extensions.ai.EXT_AI import MAX_AUDIO_BYTES, audio_bytes
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError


def encoded(size: int) -> str:
    return base64.b64encode(b"\0" * size).decode()


def test_the_largest_allowed_audio_passes():
    assert len(audio_bytes(encoded(MAX_AUDIO_BYTES))) == MAX_AUDIO_BYTES


def test_audio_one_byte_over_is_refused():
    with pytest.raises(InvalidInputExternalError, match="at most 25 MiB"):
        audio_bytes(encoded(MAX_AUDIO_BYTES + 1))


def test_an_oversized_upload_is_refused_without_decoding(monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("decoded an upload already known to be too large")

    oversized = encoded(MAX_AUDIO_BYTES + 3)
    monkeypatch.setattr(module.base64, "b64decode", never)
    with pytest.raises(InvalidInputExternalError, match="at most 25 MiB"):
        audio_bytes(oversized)


def test_empty_and_malformed_audio_keep_their_messages():
    with pytest.raises(InvalidInputExternalError, match="is empty"):
        audio_bytes("")
    with pytest.raises(InvalidInputExternalError, match="not base64"):
        audio_bytes("not base64!")

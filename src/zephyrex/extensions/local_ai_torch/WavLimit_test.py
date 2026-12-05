# SPDX-License-Identifier: AGPL-3.0-or-later
"""Transcription checks a WAV's duration from its header before reading a
sample, and decodes the samples off the event loop.

Decoding a whole upload to find its length let one over-limit file cost
gigabytes and hold the loop for seconds. Now the header is checked first:
its rate and channels are bounded, and a header claiming more frames than
the file holds (truncated or lying) is refused, so the duration it gives
bounds what decoding reads. Only audio within the limit is decoded, in the
model's worker, a block at a time into float32."""

import asyncio
import struct
import threading
import wave
from typing import Any, List

import numpy as np
import pytest

from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.extensions.local_ai_torch import PRV_Torch_Speech as speech_module
from zephyrex.extensions.local_ai_torch.EXT_Local_AI_Torch_test import wav
from zephyrex.extensions.local_ai_torch.PRV_Torch_Speech import (
    MAX_CHANNELS,
    MAX_SAMPLE_RATE,
    PRV_Torch_Speech,
    wav_audio,
    wav_samples,
)


def header(rate: int, channels: int, width: int, data_bytes: int) -> bytes:
    """A PCM WAV header alone, claiming ``data_bytes`` of samples."""
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        min(36 + data_bytes, 0xFFFFFFFF),
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        rate,
        min(rate * channels * width, 0xFFFFFFFF),
        channels * width,
        8 * width,
        b"data",
        data_bytes,
    )


@pytest.fixture
def reads(monkeypatch) -> List[int]:
    """Every frame read made, by the thread that made it."""
    made: List[int] = []
    real = wave.Wave_read.readframes

    def counted(self: Any, count: int) -> bytes:
        made.append(threading.get_ident())
        return real(self, count)

    monkeypatch.setattr(wave.Wave_read, "readframes", counted)
    return made


@pytest.fixture
def limited(monkeypatch) -> None:
    """The instance allows 1 second; the model is never reached."""
    monkeypatch.setattr(PRV_Torch_Speech, "audio_limit", classmethod(lambda c, i: 1.0))

    async def never(instance: Any, work: Any) -> Any:
        raise AssertionError("refused audio reached the model")

    monkeypatch.setattr(
        PRV_Torch_Speech, "run", classmethod(lambda c, i, w: never(i, w))
    )


async def test_an_over_limit_file_is_refused_without_reading_it(limited, reads):
    audio = wav(np.zeros(16000 * 3, np.float32), 16000)
    with pytest.raises(InvalidInputExternalError, match="at most 1 seconds"):
        await PRV_Torch_Speech.transcribe(None, audio, "a.wav", None)
    assert reads == []


@pytest.mark.parametrize(
    "audio",
    [
        # Claims 10 MB of samples, holds 1 KB: a truncated or lying header.
        header(16000, 1, 2, 10_000_000) + bytes(1000),
        # Claims almost 4 GB, the most a WAV header can (its RIFF size capped).
        header(16000, 1, 2, 0xFFFFFFF0) + bytes(64),
    ],
)
def test_a_header_claiming_more_than_the_file_holds_is_refused(audio, reads):
    with pytest.raises(InvalidInputExternalError, match="more audio than the file"):
        wav_audio(audio)
    assert reads == []


@pytest.mark.parametrize(
    "rate, channels",
    [(MAX_SAMPLE_RATE + 1, 1), (4_000_000_000, 1), (16000, MAX_CHANNELS + 1)],
)
def test_a_rate_or_channel_count_past_any_recording_is_refused(rate, channels, reads):
    """Duration is frames / rate: an absurd rate would make any number of
    samples look short."""
    audio = header(rate, channels, 2, 4 * channels) + bytes(4 * channels)
    with pytest.raises(InvalidInputExternalError, match="at most"):
        wav_audio(audio)
    assert reads == []


async def test_audio_within_the_limit_is_decoded_off_the_loop(monkeypatch, reads):
    monkeypatch.setattr(PRV_Torch_Speech, "audio_limit", classmethod(lambda c, i: 10.0))
    monkeypatch.setattr(PRV_Torch_Speech, "max_tokens", classmethod(lambda c, i, m: 8))
    monkeypatch.setattr(
        PRV_Torch_Speech, "timeout_seconds", classmethod(lambda c, i: 5.0)
    )
    monkeypatch.setattr(PRV_Torch_Speech, "model", classmethod(lambda c, i: "whisper"))
    model = speech_module.SpeechModel(None, None)

    async def run(instance: Any, work: Any) -> Any:
        return await asyncio.to_thread(work, model)

    monkeypatch.setattr(PRV_Torch_Speech, "run", classmethod(lambda c, i, w: run(i, w)))
    heard: List[int] = []

    def transcribed(speech: Any, samples: Any, rate: int, *rest: Any) -> str:
        heard.append(len(samples))
        return f"{rate}"

    monkeypatch.setattr(speech_module, "transcribed", transcribed)
    audio = wav(np.zeros(16000 * 2, np.float32), 16000)
    found = await PRV_Torch_Speech.transcribe(None, audio, "a.wav", None)
    assert found == {"text": "16000", "model": "whisper"}
    assert heard == [32000]
    assert reads and threading.get_ident() not in reads


@pytest.mark.parametrize("width, channels", [(1, 1), (2, 2), (4, 3)])
def test_a_block_decode_matches_the_whole_one(monkeypatch, width, channels):
    monkeypatch.setattr(speech_module, "DECODE_BLOCK_FRAMES", 1000)
    # 0.9 of full scale: wav() scales in float32, where a full-scale 32-bit
    # sample rounds past int32 and wraps.
    tone = 0.9 * np.sin(np.linspace(0, 40 * np.pi, 4321)).astype(np.float32)
    samples = wav_samples(wav_audio(wav(tone, 8000, width, channels)))
    assert samples.dtype == np.float32 and len(samples) == 4321
    assert np.allclose(samples, tone, atol=0.02)


def test_bytes_after_the_samples_are_not_decoded():
    audio = wav(np.ones(100, np.float32) * 0.5, 8000) + bytes(10_000)
    found = wav_audio(audio)
    assert found.frames == 100 and len(wav_samples(found)) == 100

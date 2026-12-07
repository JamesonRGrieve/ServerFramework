# SPDX-License-Identifier: AGPL-3.0-or-later
"""A speech recognition model (transformers ``AutoModelForSpeechSeq2Seq``,
such as Whisper): the text spoken in WAV audio, read in windows of the
length the model hears at once."""

import io
import re
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional, Set, Tuple

import numpy as np
import numpy.typing as npt

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ai.EXT_AI import TRANSCRIPTION
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.extensions.local_ai.LocalAI import bounded_number
from zephyrex.extensions.local_ai_torch.Torch import (
    PRETRAINED,
    TORCH_SETTINGS,
    AbstractTorchProvider,
)
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

DEFAULT_MAX_AUDIO_SECONDS = 600.0
MAX_AUDIO_SECONDS_CEILING = 4 * 3600.0
DEFAULT_WINDOW_SECONDS = 30.0
# Room left in the decoder for the tokens it is started with (language,
# task, timestamps).
DECODER_PROMPT_TOKENS = 8
_LANGUAGE = re.compile(r"^[A-Za-z]{2,20}$")
_SAMPLE_TYPES = {1: np.uint8, 2: np.int16, 4: np.int32}

Samples = npt.NDArray[np.float32]


@dataclass(frozen=True)
class SpeechModel:
    model: Any
    processor: Any


# The widest PCM a recording plausibly has: a header naming more is refused
# before a sample is read, since the duration check is frames / rate and a
# huge rate (or channel count) would otherwise pass any amount of samples.
MAX_SAMPLE_RATE = 384_000
MAX_CHANNELS = 8
# Frames decoded at a time: the decode holds one block of raw samples and
# the mono float32 result, never a float64 copy of the whole file.
DECODE_BLOCK_FRAMES = 1 << 18


@dataclass(frozen=True)
class WavAudio:
    """A WAV file's PCM format, read from its header alone."""

    audio: bytes
    width: int
    channels: int
    rate: int
    frames: int

    @property
    def seconds(self) -> float:
        return self.frames / self.rate


def wav_audio(audio: bytes) -> WavAudio:
    """``audio``'s WAV header, checked: 8, 16 or 32-bit PCM, a sane rate
    and channel count, and no more frames claimed than the file holds (a
    truncated or lying header is refused, so the duration it gives is a
    true bound on what decoding reads). No sample is read."""
    try:
        with wave.open(io.BytesIO(audio)) as reader:
            width, channels = reader.getsampwidth(), reader.getnchannels()
            rate, frames = reader.getframerate(), reader.getnframes()
    except (wave.Error, EOFError) as exc:
        raise InvalidInputExternalError(
            "local transcription reads WAV (PCM) audio"
        ) from exc
    if width not in _SAMPLE_TYPES or channels < 1 or rate < 1:
        raise InvalidInputExternalError("WAV audio is 8, 16 or 32-bit PCM")
    if rate > MAX_SAMPLE_RATE or channels > MAX_CHANNELS:
        raise InvalidInputExternalError(
            f"WAV audio is at most {MAX_SAMPLE_RATE} Hz and {MAX_CHANNELS} channels"
        )
    if frames * width * channels > len(audio):
        raise InvalidInputExternalError(
            "the WAV header claims more audio than the file holds"
        )
    return WavAudio(audio, width, channels, rate, frames)


def wav_samples(found: WavAudio) -> Samples:
    """``found``'s audio as mono float32 samples in [-1, 1], decoded a
    block at a time."""
    kind = _SAMPLE_TYPES[found.width]
    scale = np.float32(2 ** (8 * found.width - 1))
    samples = np.empty(found.frames, dtype=np.float32)
    done = 0
    with wave.open(io.BytesIO(found.audio)) as reader:
        while done < found.frames:
            block = reader.readframes(min(DECODE_BLOCK_FRAMES, found.frames - done))
            raw = np.frombuffer(block, dtype=kind)
            count = len(raw) // found.channels
            if not count:
                break
            values = raw[: count * found.channels].astype(np.float32)
            if found.width == 1:
                values -= 128.0
            values /= scale
            samples[done : done + count] = values.reshape(-1, found.channels).mean(
                axis=1
            )
            done += count
    return samples[:done]


def resampled(samples: Samples, rate: int, target: int) -> Samples:
    """``samples`` at ``target`` Hz, linearly interpolated."""
    if rate == target or not len(samples):
        return samples
    duration = len(samples) / rate
    times = np.arange(int(duration * target)) / target
    found = np.interp(times, np.arange(len(samples)) / rate, samples)
    return found.astype(np.float32)


def checked_language(language: Optional[str]) -> Optional[str]:
    if language is not None and not _LANGUAGE.match(language):
        raise InvalidInputExternalError("language is a language code or name")
    return language.lower() if language else None


class PRV_Torch_Speech(AbstractTorchProvider):
    name: ClassVar[str] = "torch_speech_recognition"
    friendly_name: ClassVar[str] = "PyTorch speech recognition model"
    description: ClassVar[str] = "Transcription with a transformers speech model"
    _abilities: ClassVar[Set[str]] = {TRANSCRIPTION}
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        *TORCH_SETTINGS,
        InstanceSetting(
            "max_audio_seconds", "The longest audio one call may send", default="600"
        ),
    )

    @classmethod
    def load_model(cls, instance: ProviderInstanceModel, directory: Path) -> Any:
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        model = cls.pretrained(AutoModelForSpeechSeq2Seq, instance, directory)
        return SpeechModel(
            model, AutoProcessor.from_pretrained(directory, **PRETRAINED)
        )

    @classmethod
    def audio_limit(cls, instance: ProviderInstanceModel) -> float:
        return bounded_number(
            cls.setting(instance, "max_audio_seconds"),
            DEFAULT_MAX_AUDIO_SECONDS,
            MAX_AUDIO_SECONDS_CEILING,
            "max_audio_seconds",
            cls.name,
        )

    @classmethod
    async def transcribe(
        cls,
        instance: ProviderInstanceModel,
        audio: bytes,
        filename: str,
        language: Optional[str],
    ) -> Dict[str, Any]:
        # The header alone is checked here, on the loop; the samples are
        # decoded in the worker, and only for audio within the limit.
        found = wav_audio(audio)
        limit = cls.audio_limit(instance)
        if found.seconds > limit:
            raise InvalidInputExternalError(f"audio is at most {limit:g} seconds")
        chosen = checked_language(language)
        max_tokens = cls.max_tokens(instance, None)
        seconds = cls.timeout_seconds(instance)
        model_name = cls.model(instance)

        def work(value: Any) -> Dict[str, Any]:
            if not isinstance(value, SpeechModel):
                raise TypeError(f"{cls.name} holds a {type(value).__name__}")
            return {
                "text": transcribed(
                    value,
                    wav_samples(found),
                    found.rate,
                    chosen,
                    max_tokens,
                    seconds,
                ),
                "model": model_name,
            }

        return await cls.run(instance, work)


def transcribed(
    speech: SpeechModel,
    samples: Samples,
    rate: int,
    language: Optional[str],
    max_tokens: int,
    seconds: float,
) -> str:
    """The text in ``samples``, window by window, within ``seconds``."""
    import torch

    extractor = speech.processor.feature_extractor
    target = int(extractor.sampling_rate)
    audio = resampled(samples, rate, target)
    window_seconds = float(getattr(extractor, "chunk_length", DEFAULT_WINDOW_SECONDS))
    window = int(window_seconds * target)
    decoder_limit = getattr(speech.model.config, "max_target_positions", None)
    if isinstance(decoder_limit, int):
        max_tokens = min(max_tokens, decoder_limit - DECODER_PROMPT_TOKENS)
    options: Dict[str, Any] = {"task": "transcribe"}
    if language:
        options["language"] = language
    deadline = time.monotonic() + seconds
    texts: List[str] = []
    for start in range(0, max(len(audio), 1), window):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        features = speech.processor(
            audio[start : start + window], sampling_rate=target, return_tensors="pt"
        ).input_features.to(speech.model.device, speech.model.dtype)
        try:
            with torch.inference_mode():
                ids = speech.model.generate(
                    features, max_new_tokens=max_tokens, max_time=remaining, **options
                )
        except ValueError as exc:
            raise InvalidInputExternalError(
                f"the model refused the request: {exc}"
            ) from exc
        texts.append(speech.processor.batch_decode(ids, skip_special_tokens=True)[0])
    return " ".join(text.strip() for text in texts if text.strip())

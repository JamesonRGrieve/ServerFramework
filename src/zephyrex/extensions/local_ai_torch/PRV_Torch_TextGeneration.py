# SPDX-License-Identifier: AGPL-3.0-or-later
"""A causal language model (transformers ``AutoModelForCausalLM``): chat
through its tokenizer's chat template (rendered sandboxed), and raw text
completion."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional, Set, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ai.EXT_AI import (
    CHAT,
    TEXT_COMPLETION,
    chat_answer,
    completion_answer,
    flatten_messages,
)
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.extensions.local_ai.LocalAI import (
    ROPE_SETTINGS,
    YARN,
    checked_temperature,
)
from zephyrex.extensions.local_ai.LocalModels import misconfigured
from zephyrex.extensions.local_ai.Placement import usable_bytes
from zephyrex.extensions.local_ai_torch.Torch import (
    PRETRAINED,
    TORCH_SETTINGS,
    AbstractTorchProvider,
    cache_bytes,
    free_bytes,
)
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

CACHES = ("full", "fp8", "offloaded")
MAX_BEAMS = 16


@dataclass(frozen=True)
class TextModel:
    model: Any
    tokenizer: Any
    # What every generation is told besides: its beams and its cache.
    generation: Dict[str, Any] = field(default_factory=dict)
    # Set to read more at once than the model as it comes (beams, a stretched
    # length): each answer is measured against the memory free first.
    enlarged: bool = False


@dataclass(frozen=True)
class Generated:
    text: str
    finish_reason: str
    input_tokens: int
    output_tokens: int


def end_of_text_ids(model: Any, tokenizer: Any) -> Set[int]:
    found = getattr(model.generation_config, "eos_token_id", None)
    ids = set(found if isinstance(found, list) else [found])
    ids.add(tokenizer.eos_token_id)
    return {i for i in ids if isinstance(i, int)}


def check_room(text_model: TextModel, tokens: int) -> None:
    """Refuse an answer whose cache of ``tokens`` would not fit in the memory
    free now: whoever may set up a model of their own sets its beams and its
    length, and running out ends every model on the device, or the server."""
    import torch

    model, generation = text_model.model, text_model.generation
    kind = generation.get("cache_implementation")
    value_bytes = 1 if kind == "quantized" else model.dtype.itemsize
    device = torch.device("cpu") if kind == "offloaded" else model.device
    rows = generation.get("num_beams", 1)
    needed = cache_bytes(model.config, tokens, rows, value_bytes)
    free = free_bytes(torch, device)
    if needed is None or free is None:
        what = "this model" if needed is None else f"device {device}"
        raise InvalidInputExternalError(
            f"{what} does not say what memory it has or takes, so it runs only "
            "without beams and rope_scaling"
        )
    if needed > usable_bytes(free):
        raise InvalidInputExternalError(
            f"{tokens} tokens with {rows} beams take {needed} bytes of memory, "
            "more than is free: ask for less text, or set fewer beams"
        )


def generate(
    text_model: TextModel,
    prompt: str,
    max_new_tokens: int,
    temperature: Optional[float],
    seconds: float,
    templated: bool,
) -> Generated:
    """``prompt`` continued by at most ``max_new_tokens`` tokens, for at
    most ``seconds``; greedy at temperature 0, the model's own sampling
    defaults when no temperature is given. A ``templated`` prompt already
    carries its special tokens."""
    import torch

    model, tokenizer = text_model.model, text_model.tokenizer
    batch = tokenizer(prompt, return_tensors="pt", add_special_tokens=not templated)
    prompt_length = int(batch["input_ids"].shape[1])
    window = getattr(model.config, "max_position_embeddings", None)
    if isinstance(window, int) and prompt_length >= window:
        raise InvalidInputExternalError(
            f"the prompt is {prompt_length} tokens; the model reads at most {window}"
        )
    if text_model.enlarged:
        check_room(text_model, prompt_length + max_new_tokens)
    sampling: Dict[str, Any] = {}
    if temperature == 0:
        sampling = {"do_sample": False}
    elif temperature is not None:
        sampling = {"do_sample": True, "temperature": temperature}
    pad = tokenizer.pad_token_id
    with torch.inference_mode():
        output = model.generate(
            **batch.to(model.device),
            max_new_tokens=max_new_tokens,
            max_time=seconds,
            pad_token_id=pad if pad is not None else tokenizer.eos_token_id,
            **text_model.generation,
            **sampling,
        )
    new = output[0][prompt_length:].tolist()
    ended = bool(new) and new[-1] in end_of_text_ids(model, tokenizer)
    return Generated(
        tokenizer.decode(new, skip_special_tokens=True),
        "stop" if ended else "length",
        prompt_length,
        len(new),
    )


class PRV_Torch_TextGeneration(AbstractTorchProvider):
    name: ClassVar[str] = "torch_text_generation"
    friendly_name: ClassVar[str] = "PyTorch text model"
    description: ClassVar[str] = "Chat and text completion with a transformers model"
    _abilities: ClassVar[Set[str]] = {CHAT, TEXT_COMPLETION}

    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        *TORCH_SETTINGS,
        InstanceSetting(
            "cache",
            "How the model keeps the text it has read: full, fp8 (8 bits a "
            "value: less memory, less exact) or offloaded (in the server's "
            "memory between uses: slower, on a cuda device only)",
            default="full",
        ),
        InstanceSetting(
            "beams",
            "How many answers are tried side by side, the likeliest kept; each "
            f"takes a cache and time of its own (1 to {MAX_BEAMS})",
            default="1",
        ),
        *ROPE_SETTINGS,
    )

    @classmethod
    def load_model(cls, instance: ProviderInstanceModel, directory: Path) -> Any:
        from transformers import AutoModelForCausalLM, AutoTokenizer

        beams = cls.beams(instance)
        kept = cls.one_of(instance, "cache", CACHES)
        if kept == "offloaded" and not cls.device_name(instance).startswith("cuda"):
            raise misconfigured("cache offloaded is for a cuda device", cls.name)
        options: Dict[str, Any] = {}
        scaling = cls.rope_scaling(instance)
        if scaling is not None:
            options["config"] = cls.stretched(directory, *scaling)
        model = cls.pretrained(AutoModelForCausalLM, instance, directory, **options)
        generation: Dict[str, Any] = {"num_beams": beams} if beams > 1 else {}
        if kept == "offloaded":
            generation["cache_implementation"] = "offloaded"
        elif kept == "fp8":
            cls.check_fp8(model)
            generation["cache_implementation"] = "quantized"
            generation["cache_config"] = {"backend": "fp8"}
        tokenizer = AutoTokenizer.from_pretrained(directory, **PRETRAINED)
        enlarged = beams > 1 or scaling is not None
        return TextModel(model, tokenizer, generation, enlarged)

    @classmethod
    def beams(cls, instance: ProviderInstanceModel) -> int:
        chosen = (cls.setting(instance, "beams") or "1").strip()
        if not chosen.isdigit() or not 1 <= int(chosen) <= MAX_BEAMS:
            raise misconfigured(
                f"beams is a whole number from 1 to {MAX_BEAMS}", cls.name
            )
        return int(chosen)

    @classmethod
    def check_fp8(cls, model: Any) -> None:
        """Refuse, when the model loads and not at its first answer, one
        whose cache transformers can't keep in 8 bits."""
        from transformers import QuantizedCache

        try:
            QuantizedCache(backend="fp8", config=model.config)
        except (TypeError, ValueError) as exc:
            raise misconfigured(
                f"this model can't use cache fp8 here: {exc}", cls.name
            ) from exc

    @classmethod
    def stretched(cls, directory: Path, method: str, times: float) -> Any:
        """The model's configuration, set to read ``times`` the length it
        was trained on."""
        from transformers import AutoConfig

        config = AutoConfig.from_pretrained(directory, **PRETRAINED)
        text = config.get_text_config(decoder=True)
        rope = getattr(text, "rope_parameters", None) or {}
        length = rope.get("original_max_position_embeddings") or getattr(
            text, "max_position_embeddings", None
        )
        # Neither a model without rotary positions, nor one with several kinds.
        if not rope.get("rope_theta") or not isinstance(length, int):
            raise misconfigured("rope_scaling doesn't suit this model", cls.name)
        chosen = {
            "rope_type": method,
            "rope_theta": rope["rope_theta"],
            "factor": times,
        }
        if "partial_rotary_factor" in rope:
            chosen["partial_rotary_factor"] = rope["partial_rotary_factor"]
        if method == YARN:
            chosen["original_max_position_embeddings"] = length
        text.rope_parameters = chosen
        text.max_position_embeddings = int(length * times)
        return config

    @classmethod
    def text_model(cls, value: Any) -> TextModel:
        if not isinstance(value, TextModel):
            raise TypeError(f"{cls.name} holds a {type(value).__name__}, not a model")
        return value

    @classmethod
    def bounds(
        cls,
        instance: ProviderInstanceModel,
        max_tokens: Optional[int],
        temperature: Optional[float],
    ) -> Tuple[int, Optional[float], float]:
        return (
            cls.max_tokens(instance, max_tokens),
            checked_temperature(temperature),
            cls.timeout_seconds(instance),
        )

    @classmethod
    def chat_prompt(cls, tokenizer: Any, turns: List[Dict[str, str]]) -> str:
        """The conversation as the model was trained to read it, or as a
        labelled transcript when its tokenizer has no chat template."""
        if tokenizer.chat_template:
            prompt = tokenizer.apply_chat_template(
                turns, add_generation_prompt=True, tokenize=False
            )
            return str(prompt)
        return f"{flatten_messages(turns)}\nAssistant:"

    @classmethod
    async def complete(
        cls,
        instance: ProviderInstanceModel,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        max_tokens: Optional[int],
        temperature: Optional[float],
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        # Extra request fields name an HTTP API's; a model run in-process has none.
        del params
        turns = cls.plain_messages(messages, tools)
        limit, chosen, seconds = cls.bounds(instance, max_tokens, temperature)
        model = cls.model(instance)

        def work(value: Any) -> Dict[str, Any]:
            text_model = cls.text_model(value)
            prompt = cls.chat_prompt(text_model.tokenizer, turns)
            found = generate(text_model, prompt, limit, chosen, seconds, True)
            return chat_answer(
                found.text.strip(),
                None,
                found.finish_reason,
                model,
                found.input_tokens,
                found.output_tokens,
            )

        return await cls.run(instance, work)

    @classmethod
    async def continue_text(
        cls,
        instance: ProviderInstanceModel,
        prompt: str,
        max_tokens: Optional[int],
        temperature: Optional[float],
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        limit, chosen, seconds = cls.bounds(instance, max_tokens, temperature)
        model = cls.model(instance)

        def work(value: Any) -> Dict[str, Any]:
            found = generate(
                cls.text_model(value), prompt, limit, chosen, seconds, False
            )
            return completion_answer(
                found.text,
                found.finish_reason,
                model,
                found.input_tokens,
                found.output_tokens,
            )

        return await cls.run(instance, work)

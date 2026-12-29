# SPDX-License-Identifier: AGPL-3.0-or-later
"""GGUF models run by llama.cpp (llama-cpp-python): what loading one
takes, and the deadline every generation stops at.

llama.cpp's bindings are imported on first use (a model load, a chat), never
at import: a process without them, or whose CPU they can't run on, still
imports the extension, its providers and everything that lists them."""

import time
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    cast,
)

import numpy as np
import numpy.typing as npt
from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ExternalErrors import InvalidInputExternalError
from zephyrex.extensions.local_ai.Hardware import drm_gpus, nvidia_gpus
from zephyrex.extensions.local_ai.LocalAI import (
    LOCAL_MODEL_SETTINGS,
    ROPE_SETTINGS,
    AbstractLocalAIProvider,
    bounded_number,
    checked_temperature,
)
from zephyrex.extensions.local_ai.LocalModels import misconfigured
from zephyrex.extensions.local_ai.Placement import (
    KV_BYTES_PER_VALUE,
    PLACING,
    Placement,
    UnknownGPUOrder,
    checked_split,
    fit,
    gguf_layers,
    in_amd_order,
    in_cuda_order,
)
from zephyrex.extensions.local_ai.Requirements import GPURuntime
from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

if TYPE_CHECKING:
    from llama_cpp import Llama, LogitsProcessorList
    from llama_cpp.llama_types import ChatCompletionRequestMessage


def llama_cpp() -> Any:
    """The llama.cpp bindings, imported when first needed."""
    import llama_cpp as bindings

    return bindings


def is_llama(value: Any) -> bool:
    """Whether ``value`` is a loaded llama.cpp model. Never imports the
    bindings: with them not loaded, nothing can be one."""
    import sys

    bindings = sys.modules.get("llama_cpp")
    return bindings is not None and isinstance(value, bindings.Llama)


DEFAULT_CONTEXT_LENGTH = 2048
MAX_CONTEXT_LENGTH = 1024 * 1024
MAX_THREADS = 1024
MAX_GPU_LAYERS = 100000
AUTO = "auto"
# Bytes a cached value takes in each type llama.cpp may keep it in, the
# default first: blocks of 32 values with a 2-byte scale.
CACHE_VALUE_BYTES = {"f16": KV_BYTES_PER_VALUE, "q8_0": 34 / 32, "q4_0": 18 / 32}
CACHE_DEVICES = ("gpu", "cpu")
GGUF_GPU_INSTALL = (
    "Install llama-cpp-python built for the GPU: "
    "https://github.com/abetlen/llama-cpp-python#supported-backends"
)

GGUF_DEPENDENCIES = Dependencies(
    [
        PIP_Dependency(
            name="llama-cpp-python",
            friendly_name="llama.cpp Python bindings",
            semver=">=0.3.35",
            reason="Runs GGUF models",
        )
    ]
)


class DeadlineStop:
    """A logits processor that ends generation once ``deadline`` (a
    ``time.monotonic()`` value) passes, by leaving only end-of-text
    possible; ``fired`` records that it did."""

    def __init__(self, deadline: float, end_of_text: int) -> None:
        self.deadline = deadline
        self.end_of_text = end_of_text
        self.fired = False

    def __call__(
        self, input_ids: npt.NDArray[np.intc], scores: npt.NDArray[np.single]
    ) -> npt.NDArray[np.single]:
        if time.monotonic() < self.deadline:
            return scores
        self.fired = True
        ended = np.full_like(scores, -np.inf)
        ended[self.end_of_text] = 0.0
        return ended


def llama_messages(
    turns: List[Dict[str, str]],
) -> List["ChatCompletionRequestMessage"]:
    """Plain ``{role, content}`` turns as llama.cpp's chat messages."""
    from llama_cpp.llama_types import (
        ChatCompletionRequestAssistantMessage,
        ChatCompletionRequestSystemMessage,
        ChatCompletionRequestUserMessage,
    )

    found: List["ChatCompletionRequestMessage"] = []
    for turn in turns:
        role, content = turn["role"], turn["content"]
        if role == "system":
            found.append(
                ChatCompletionRequestSystemMessage(role="system", content=content)
            )
        elif role == "assistant":
            found.append(
                ChatCompletionRequestAssistantMessage(role="assistant", content=content)
            )
        else:
            found.append(ChatCompletionRequestUserMessage(role="user", content=content))
    return found


def library_failure(exc: ValueError) -> InvalidInputExternalError:
    """llama.cpp refuses a prompt longer than the context with a
    ValueError: the caller's to shorten."""
    return InvalidInputExternalError(f"the model refused the input: {exc}")


class AbstractGGUFProvider(AbstractLocalAIProvider):
    """A GGUF model; each instance is one model file (the first ``.gguf``
    of its files: a split model's first part)."""

    dependencies: ClassVar[Dependencies] = GGUF_DEPENDENCIES
    # Whether llama.cpp loads the model to embed rather than to generate.
    embedding: ClassVar[bool] = False
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = (
        *LOCAL_MODEL_SETTINGS,
        InstanceSetting("context_length", "Context window in tokens", default="2048"),
        InstanceSetting("threads", "CPU threads to run on (empty: llama.cpp chooses)"),
        InstanceSetting(
            "gpu_layers",
            "Layers to offload to the GPU (0: CPU only; auto: as many as fit in "
            "the memory the NVIDIA GPUs have free, or without one the AMD GPUs)",
            default="0",
        ),
        InstanceSetting(
            "gpu_split",
            "Each GPU's share of the offloaded layers, such as 3,1 (empty: "
            "llama.cpp chooses; auto layers are split by free memory)",
        ),
        InstanceSetting(
            "cache_type",
            "How exactly the model keeps the text it has read: f16, or q8_0 "
            "(about half the memory) or q4_0 (about a quarter, less exact)",
            default="f16",
        ),
        InstanceSetting(
            "cache_device",
            "Where it keeps it: gpu (beside the offloaded layers), or cpu (the "
            "server's memory: slower, and leaves the GPU to the model)",
            default="gpu",
        ),
        *ROPE_SETTINGS,
    )

    @classmethod
    def model_file(cls, instance: ProviderInstanceModel, directory: Path) -> Path:
        weights = sorted(
            f.path for f in cls.spec(instance).files if f.path.endswith(".gguf")
        )
        if not weights:
            raise misconfigured("files name no .gguf file", cls.name)
        return directory / weights[0]

    @classmethod
    def whole_number(
        cls, instance: ProviderInstanceModel, key: str, default: int, ceiling: int
    ) -> int:
        value = cls.setting(instance, key)
        if not value:
            return default
        if not value.isdigit() or int(value) > ceiling:
            raise misconfigured(f"{key} is a whole number up to {ceiling}", cls.name)
        return int(value)

    @classmethod
    def places_itself(cls, instance: ProviderInstanceModel) -> bool:
        return (cls.setting(instance, "gpu_layers") or "").lower() == AUTO

    @classmethod
    def wants_gpu(cls, instance: ProviderInstanceModel) -> bool:
        """``auto`` asks for none: it runs on the CPU where there is none."""
        if cls.places_itself(instance):
            return False
        return (cls.setting(instance, "gpu_layers") or "0").strip("0") != ""

    @classmethod
    def placement(cls, instance: ProviderInstanceModel, directory: Path) -> Placement:
        """The layers to offload and each GPU's share, as the instance sets
        them or, for ``auto``, as the memory free now allows."""
        split = cls.setting(instance, "gpu_split")
        if cls.places_itself(instance):
            if split:
                raise misconfigured(
                    "gpu_split goes with a number of gpu_layers, not auto", cls.name
                )
            return cls._fitted(instance, directory)
        layers = cls.whole_number(instance, "gpu_layers", 0, MAX_GPU_LAYERS)
        if not split:
            return Placement(layers)
        try:
            return Placement(layers, checked_split(split))
        except ValueError as exc:
            raise misconfigured(
                "gpu_split is a share per GPU, such as 3,1", cls.name
            ) from exc

    @classmethod
    def _fitted(cls, instance: ProviderInstanceModel, directory: Path) -> Placement:
        if not llama_cpp().llama_supports_gpu_offload():
            return Placement(0)
        try:
            # NVIDIA cards all hidden from CUDA mean none, not the AMD ones.
            nvidia = nvidia_gpus()
            gpus = (
                in_cuda_order(nvidia)
                if nvidia
                else in_amd_order(
                    [gpu for gpu in drm_gpus() if gpu["memory_free_bytes"] is not None]
                )
            )
        except UnknownGPUOrder as exc:
            raise misconfigured(str(exc), cls.name) from exc
        if not gpus:
            return Placement(0)
        # Only the file's header and vocabulary are read for its metadata.
        header = llama_cpp().Llama(
            model_path=str(cls.model_file(instance, directory)),
            vocab_only=True,
            verbose=False,
        )
        try:
            metadata = dict(header.metadata)
        finally:
            header.close()
        weights = sum(
            (directory / f.path).stat().st_size
            for f in cls.spec(instance).files
            if f.path.endswith(".gguf")
        )
        sized = gguf_layers(
            metadata,
            weights,
            cls.context_length(instance),
            cls.gpu_cache_value_bytes(instance),
        )
        if sized is None:
            logger.warning(
                "%s does not say how many layers it has: it runs on the CPU",
                instance.name,
            )
            return Placement(0)
        layers, layer_bytes = sized
        placed = fit(layers, layer_bytes, [gpu["memory_free_bytes"] for gpu in gpus])
        logger.info(
            "%s: %d of %d layers on the GPUs, split %s",
            instance.name,
            placed.gpu_layers,
            layers,
            placed.shares,
        )
        return placed

    @classmethod
    def context_length(cls, instance: ProviderInstanceModel) -> int:
        return int(
            bounded_number(
                cls.setting(instance, "context_length"),
                DEFAULT_CONTEXT_LENGTH,
                MAX_CONTEXT_LENGTH,
                "context_length",
                cls.name,
            )
        )

    @classmethod
    def gpu_runtime(cls) -> Optional[GPURuntime]:
        """Whether llama.cpp was built to offload to a GPU (CUDA, Vulkan or
        Metal; it does not say which). Without it ``gpu_layers`` is ignored
        and the model runs on the CPU, so this is reported, never refused."""
        return GPURuntime(
            "llama.cpp",
            bool(llama_cpp().llama_supports_gpu_offload()),
            GGUF_GPU_INSTALL,
        )

    @classmethod
    def load_model(cls, instance: ProviderInstanceModel, directory: Path) -> Any:
        if cls.places_itself(instance):
            with PLACING:
                return cls._load(instance, directory)
        return cls._load(instance, directory)

    @classmethod
    def _load(cls, instance: ProviderInstanceModel, directory: Path) -> Any:
        threads = cls.whole_number(instance, "threads", 0, MAX_THREADS)
        placed = cls.placement(instance, directory)
        return llama_cpp().Llama(
            model_path=str(cls.model_file(instance, directory)),
            n_ctx=cls.context_length(instance),
            n_threads=threads or None,
            n_gpu_layers=placed.gpu_layers,
            tensor_split=list(placed.shares) if any(placed.shares) else None,
            embedding=cls.embedding,
            verbose=False,
            **cls.cache_arguments(instance),
            **cls.rope_arguments(instance),
        )

    @classmethod
    def cache_arguments(cls, instance: ProviderInstanceModel) -> Dict[str, Any]:
        """How llama.cpp keeps the text a model has read, where the instance
        says other than llama.cpp's defaults. A smaller cache needs flash
        attention: without it llama.cpp refuses to store the values so."""
        found: Dict[str, Any] = {}
        chosen = cls.one_of(instance, "cache_type", tuple(CACHE_VALUE_BYTES))
        if chosen != "f16":
            kind = getattr(llama_cpp(), f"GGML_TYPE_{chosen.upper()}")
            found.update(type_k=kind, type_v=kind, flash_attn=True)
        if cls.one_of(instance, "cache_device", CACHE_DEVICES) == "cpu":
            found["offload_kqv"] = False
        return found

    @classmethod
    def rope_arguments(cls, instance: ProviderInstanceModel) -> Dict[str, Any]:
        """llama.cpp takes the scale as a fraction, and the length the model
        was trained on from its file."""
        scaling = cls.rope_scaling(instance)
        if scaling is None:
            return {}
        method, times = scaling
        return {
            "rope_scaling_type": getattr(
                llama_cpp(), f"LLAMA_ROPE_SCALING_TYPE_{method.upper()}"
            ),
            "rope_freq_scale": 1 / times,
        }

    @classmethod
    def gpu_cache_value_bytes(cls, instance: ProviderInstanceModel) -> float:
        """What one cached value takes on the GPU: nothing kept elsewhere."""
        if cls.one_of(instance, "cache_device", CACHE_DEVICES) == "cpu":
            return 0
        return CACHE_VALUE_BYTES[
            cls.one_of(instance, "cache_type", tuple(CACHE_VALUE_BYTES))
        ]

    @classmethod
    def close_model(cls, value: Any) -> None:
        if is_llama(value):
            value.close()
        super().close_model(value)

    @classmethod
    def llama(cls, value: Any) -> "Llama":
        if not is_llama(value):
            raise TypeError(f"{cls.name} holds a {type(value).__name__}, not a model")
        return cast("Llama", value)

    @classmethod
    def generation(
        cls,
        instance: ProviderInstanceModel,
        max_tokens: Optional[int],
        temperature: Optional[float],
    ) -> Tuple[Dict[str, Any], float]:
        """The bounded generation arguments for one call, and how long it
        may run."""
        arguments: Dict[str, Any] = {"max_tokens": cls.max_tokens(instance, max_tokens)}
        if checked_temperature(temperature) is not None:
            arguments["temperature"] = temperature
        return arguments, cls.timeout_seconds(instance)

    @classmethod
    def stopper(
        cls, llama: "Llama", seconds: float
    ) -> Tuple[DeadlineStop, "LogitsProcessorList"]:
        stop = DeadlineStop(time.monotonic() + seconds, llama.token_eos())
        return stop, llama_cpp().LogitsProcessorList([stop])

    @classmethod
    def finish(cls, reason: Optional[str], stop: DeadlineStop) -> Optional[str]:
        return "length" if stop.fired else reason

    @classmethod
    def token_counts(
        cls, usage: Optional[Mapping[str, Any]]
    ) -> Tuple[Optional[int], Optional[int]]:
        """An answer's input and output token counts."""
        found = usage or {}
        return found.get("prompt_tokens"), found.get("completion_tokens")


def embedding_rows(
    data: Sequence[Mapping[str, Any]], count: int, provider: str
) -> List[List[float]]:
    """The pooled vectors of a ``create_embedding`` answer, in input order."""
    rows = sorted(data, key=lambda row: int(row.get("index", 0)))
    vectors: List[List[float]] = []
    for row in rows:
        vector = row.get("embedding")
        if not isinstance(vector, list) or not all(
            isinstance(v, (int, float)) for v in vector
        ):
            raise misconfigured("the model gives no pooled embedding", provider)
        vectors.append([float(v) for v in vector])
    if len(vectors) != count:
        raise misconfigured(f"{len(vectors)} embeddings for {count} texts", provider)
    return vectors

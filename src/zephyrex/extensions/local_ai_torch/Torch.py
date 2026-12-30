# SPDX-License-Identifier: AGPL-3.0-or-later
"""PyTorch models through transformers: the device and precision a model
runs at, and how its files are loaded.

Files are only ever read from the model's verified directory
(``local_files_only``), weights only from safetensors (a pickled
``.bin`` can run code as it loads), and never with code a repository
ships (``trust_remote_code`` off).

torch and transformers are imported where a model is loaded or run, never
at module import: loading the extension and discovering its providers
(every app that names it, every test that boots one) must not pay torch's
import, which on a busy or cold host takes minutes."""

import json
import math
import re
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, ContextManager, Dict, Optional, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ExternalErrors import PermanentExternalError
from zephyrex.extensions.local_ai.LocalAI import (
    LOCAL_MODEL_SETTINGS,
    AbstractLocalAIProvider,
)
from zephyrex.extensions.local_ai.Hardware import available_memory
from zephyrex.extensions.local_ai.LocalModels import misconfigured
from zephyrex.extensions.local_ai.Placement import PLACING, roomiest
from zephyrex.extensions.local_ai.Requirements import (
    GPURuntime,
    explain,
    gpu_requirement,
)
from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceModel

if TYPE_CHECKING:
    import torch

TORCH_DEPENDENCIES = Dependencies(
    [
        PIP_Dependency(
            name="torch",
            friendly_name="PyTorch",
            semver=">=2.13.0",
            reason="Runs the models",
        ),
        PIP_Dependency(
            name="transformers",
            friendly_name="Hugging Face Transformers",
            semver=">=5.15.1",
            reason="Loads models, tokenizers and processors",
        ),
    ]
)

TORCH_GPU_INSTALL = (
    "Install a build of PyTorch for this server's GPU (CUDA for NVIDIA, ROCm "
    "for AMD, XPU for Intel): https://pytorch.org/get-started/locally/"
)
AUTO = "auto"
DEVICES = "cpu, cuda, cuda:N, xpu, xpu:N, mps or auto"
_DEVICE = re.compile(r"^(auto|cpu|mps|(cuda|xpu)(:[0-9]{1,2})?)$")
DTYPE_BYTES = {"float32": 4, "float16": 2, "bfloat16": 2}
DTYPES: Tuple[str, ...] = ("float32", "float16", "bfloat16")
# What every from_pretrained call is given: the verified files only, and
# none of a repository's own code.
PRETRAINED: Dict[str, Any] = {"local_files_only": True, "trust_remote_code": False}
TORCH_SETTINGS: Tuple[InstanceSetting, ...] = (
    *LOCAL_MODEL_SETTINGS,
    InstanceSetting(
        "device",
        f"{DEVICES}. An AMD card is cuda too, with PyTorch's ROCm build, and an "
        "Intel one xpu. auto: the card with the most free memory, or the CPU "
        "when none holds the model",
        default="cpu",
    ),
    InstanceSetting("dtype", "float32, float16 or bfloat16", default="float32"),
)


# The most a safetensors header may take, by the format's own reader.
MAX_HEADER_BYTES = 100_000_000


def weights_bytes(directory: Path, value_bytes: int) -> int:
    """What the model in ``directory`` takes in memory with ``value_bytes``
    to a number, from the headers of its safetensors files: they may keep
    their numbers in another precision than the model is loaded in."""
    total = 0
    for path in directory.rglob("*.safetensors"):
        with path.open("rb") as file:
            length = int.from_bytes(file.read(8), "little")
            if length > min(path.stat().st_size, MAX_HEADER_BYTES):
                raise ValueError(f"{path.name} is not a safetensors file")
            raw = file.read(length)
        try:
            for name, tensor in json.loads(raw).items():
                if name == "__metadata__":
                    continue
                start, end = tensor["data_offsets"]
                whole = not str(tensor["dtype"]).startswith(("F", "BF"))
                total += (
                    end - start if whole else math.prod(tensor["shape"]) * value_bytes
                )
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as exc:
            raise ValueError(f"{path.name} is not a safetensors file") from exc
    return total


def free_cards(torch_module: Any) -> Dict[str, int]:
    """Each card PyTorch can use here, by its device name, and its free
    bytes: asked of PyTorch itself, so the numbers are its own."""
    found: Dict[str, int] = {}
    for kind in ("cuda", "xpu"):
        cards = getattr(torch_module, kind, None)
        if cards is None or not cards.is_available():
            continue
        for number in range(cards.device_count()):
            try:
                found[f"{kind}:{number}"] = int(cards.mem_get_info(number)[0])
            except (AttributeError, RuntimeError) as exc:
                logger.warning(
                    "%s:%d does not say what memory it has free: %s", kind, number, exc
                )
    return found


def free_bytes(torch_module: Any, device: Any) -> Optional[int]:
    """What a model on ``device`` can still take: a card's free memory and
    what PyTorch holds of it unused, or the server's own. None for a card
    that does not say."""
    if device.type not in ("cuda", "xpu"):
        return available_memory()
    cards = getattr(torch_module, device.type)
    try:
        held = cards.memory_reserved(device) - cards.memory_allocated(device)
        return int(cards.mem_get_info(device)[0]) + max(0, int(held))
    except (AttributeError, RuntimeError):
        return None


def cache_bytes(config: Any, tokens: int, rows: int, value_bytes: int) -> Optional[int]:
    """What keeping ``tokens`` read tokens takes for ``rows`` texts side by
    side: a key and a value per layer and head. None for a model that does
    not say its sizes; a layer that keeps something else counts nothing."""
    text = config.get_text_config(decoder=True)
    names = ("num_hidden_layers", "num_attention_heads", "hidden_size")
    sizes = [getattr(text, name, None) for name in names]
    told = [size for size in sizes if isinstance(size, int) and size > 0]
    if len(told) != len(names):
        return None
    layers, heads, width = told
    kept_heads = getattr(text, "num_key_value_heads", None) or heads
    head_width = getattr(text, "head_dim", None) or width // heads
    window = getattr(text, "sliding_window", None) or tokens
    kinds = getattr(text, "layer_types", None) or ["full_attention"] * layers
    lengths = {"full_attention": tokens, "sliding_attention": min(tokens, window)}
    read = sum(lengths.get(kind, 0) for kind in kinds)
    return int(2 * read * kept_heads * head_width * rows * value_bytes)


class AbstractTorchProvider(AbstractLocalAIProvider):
    """A PyTorch model; each instance is one model directory."""

    dependencies: ClassVar[Dependencies] = TORCH_DEPENDENCIES
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = TORCH_SETTINGS

    @classmethod
    def device_name(cls, instance: ProviderInstanceModel) -> str:
        chosen = cls.setting(instance, "device") or "cpu"
        if not _DEVICE.match(chosen):
            raise misconfigured(f"device is {DEVICES}", cls.name)
        return chosen

    @classmethod
    def device(cls, instance: ProviderInstanceModel, directory: Path) -> "torch.device":
        """Where the model in ``directory`` is to run: for ``auto``, as the
        memory free now allows."""
        chosen = cls.device_name(instance)
        import torch

        if chosen == AUTO:
            value_bytes = DTYPE_BYTES[cls.dtype_name(instance)]
            needed = weights_bytes(directory, value_bytes)
            chosen = roomiest(needed, free_cards(torch)) or "cpu"
            logger.info("%s: on %s", instance.name, chosen)
        return torch.device(chosen)

    @classmethod
    def wants_gpu(cls, instance: ProviderInstanceModel) -> bool:
        """``auto`` asks for none: it runs on the CPU where there is none."""
        return (cls.setting(instance, "device") or "cpu").startswith(("cuda", "xpu"))

    @classmethod
    def gpu_runtime(cls) -> Optional[GPURuntime]:
        import torch

        built_for: Optional[str] = torch.version.cuda
        # The ROCm build names the HIP it is for; the XPU build, its toolkit.
        others = (getattr(torch.version, name, None) for name in ("hip", "xpu"))
        return GPURuntime(
            "PyTorch",
            built_for is not None or any(others),
            TORCH_GPU_INSTALL,
            built_for,
        )

    @classmethod
    def check_runnable(cls, instance: ProviderInstanceModel) -> None:
        """A model set to run on a GPU needs a build of PyTorch that can use
        one, and a CUDA build a driver new enough: without them loading it
        fails only after its files are downloaded, and says less."""
        cls.device_name(instance)
        if not cls.wants_gpu(instance):
            return
        runtime = cls.gpu_runtime()
        if runtime is None:
            return
        gpu = gpu_requirement(runtime, [instance.name])
        if not gpu.ok:
            raise PermanentExternalError(
                f"{instance.name} can't run on the GPU: {explain([gpu])}",
                provider=cls.name,
            )

    @classmethod
    def dtype_name(cls, instance: ProviderInstanceModel) -> str:
        chosen = cls.setting(instance, "dtype") or "float32"
        if chosen not in DTYPES:
            raise misconfigured(f"dtype is one of {', '.join(DTYPES)}", cls.name)
        return chosen

    @classmethod
    def dtype(cls, instance: ProviderInstanceModel) -> "torch.dtype":
        chosen = cls.dtype_name(instance)
        import torch

        dtypes: Dict[str, torch.dtype] = {
            "float32": torch.float32,
            "float16": torch.float16,
            "bfloat16": torch.bfloat16,
        }
        return dtypes[chosen]

    @classmethod
    def pretrained(
        cls,
        auto_class: Any,
        instance: ProviderInstanceModel,
        directory: Path,
        **options: Any,
    ) -> Any:
        """The weights in ``directory`` loaded by the transformers
        ``auto_class``, from safetensors only, on the instance's device
        for inference; ``options`` go to it too. Loaded before the
        tokenizer or processor, so a model refused here reads nothing
        else."""
        import torch

        dtype = cls.dtype(instance)
        placing: ContextManager[Any] = (
            PLACING if cls.device_name(instance) == AUTO else nullcontext()
        )
        with placing:
            device = cls.device(instance, directory)
            model = auto_class.from_pretrained(
                directory, dtype=dtype, use_safetensors=True, **options, **PRETRAINED
            )
            if not isinstance(model, torch.nn.Module):
                raise TypeError(f"{cls.name} loaded a {type(model).__name__}")
            return model.to(device).eval()

    @classmethod
    def close_model(cls, value: Any) -> None:
        super().close_model(value)
        # A model was loaded, so torch is imported; never import it here.
        loaded = sys.modules.get("torch")
        for kind in ("cuda", "xpu"):
            cards = getattr(loaded, kind, None)
            if cards is not None and cards.is_available():
                cards.empty_cache()

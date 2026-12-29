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

import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Dict, Optional, Tuple

from zephyrex.extensions.AbstractExtensionProvider import InstanceSetting
from zephyrex.extensions.ExternalErrors import PermanentExternalError
from zephyrex.extensions.local_ai.LocalAI import (
    LOCAL_MODEL_SETTINGS,
    AbstractLocalAIProvider,
)
from zephyrex.extensions.local_ai.LocalModels import misconfigured
from zephyrex.extensions.local_ai.Requirements import (
    GPURuntime,
    explain,
    gpu_requirement,
)
from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency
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
    "Install a CUDA build of PyTorch: https://pytorch.org/get-started/locally/"
)
_DEVICE = re.compile(r"^(cpu|mps|cuda(:[0-9]{1,2})?)$")
DTYPES: Tuple[str, ...] = ("float32", "float16", "bfloat16")
# What every from_pretrained call is given: the verified files only, and
# none of a repository's own code.
PRETRAINED: Dict[str, Any] = {"local_files_only": True, "trust_remote_code": False}
TORCH_SETTINGS: Tuple[InstanceSetting, ...] = (
    *LOCAL_MODEL_SETTINGS,
    InstanceSetting("device", "cpu, cuda, cuda:N or mps", default="cpu"),
    InstanceSetting("dtype", "float32, float16 or bfloat16", default="float32"),
)


class AbstractTorchProvider(AbstractLocalAIProvider):
    """A PyTorch model; each instance is one model directory."""

    dependencies: ClassVar[Dependencies] = TORCH_DEPENDENCIES
    instance_settings: ClassVar[Tuple[InstanceSetting, ...]] = TORCH_SETTINGS

    @classmethod
    def device_name(cls, instance: ProviderInstanceModel) -> str:
        chosen = cls.setting(instance, "device") or "cpu"
        if not _DEVICE.match(chosen):
            raise misconfigured("device is cpu, cuda, cuda:N or mps", cls.name)
        return chosen

    @classmethod
    def device(cls, instance: ProviderInstanceModel) -> "torch.device":
        chosen = cls.device_name(instance)
        import torch

        return torch.device(chosen)

    @classmethod
    def wants_gpu(cls, instance: ProviderInstanceModel) -> bool:
        return (cls.setting(instance, "device") or "cpu").startswith("cuda")

    @classmethod
    def gpu_runtime(cls) -> Optional[GPURuntime]:
        import torch

        built_for: Optional[str] = torch.version.cuda
        return GPURuntime(
            "PyTorch", built_for is not None, TORCH_GPU_INSTALL, built_for
        )

    @classmethod
    def check_runnable(cls, instance: ProviderInstanceModel) -> None:
        """A model set to run on ``cuda`` needs a CUDA build of PyTorch and
        a driver new enough for it: without them loading it fails only after
        its files are downloaded, and says less."""
        if not cls.device_name(instance).startswith("cuda"):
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
    def dtype(cls, instance: ProviderInstanceModel) -> "torch.dtype":
        chosen = cls.setting(instance, "dtype") or "float32"
        if chosen not in DTYPES:
            raise misconfigured(f"dtype is one of {', '.join(DTYPES)}", cls.name)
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

        device, dtype = cls.device(instance), cls.dtype(instance)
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
        if loaded is not None and loaded.cuda.is_available():
            loaded.cuda.empty_cache()

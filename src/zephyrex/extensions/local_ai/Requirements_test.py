# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a local model format needs is checked, and what is missing says how
to install it (AGInYourPC #25): packages at boot, the GPU when a model set
to use it is loaded, before its files are downloaded."""

from types import SimpleNamespace
from typing import Any, ClassVar, Dict, List, Optional

import pytest

from zephyrex.extensions.ExternalErrors import PermanentExternalError
from zephyrex.extensions.local_ai import Hardware, LocalAI
from zephyrex.extensions.local_ai.LocalAI import (
    AbstractLocalAIExtension,
    AbstractLocalAIProvider,
)
from zephyrex.extensions.local_ai.Requirements import (
    GPURuntime,
    gpu_requirement,
    package_requirements,
)
from zephyrex.extensions.local_ai_torch.Torch import AbstractTorchProvider
from zephyrex.lib.Dependencies import Dependencies, PIP_Dependency

HEADER = (
    "| NVIDIA-SMI 550.54.14    Driver Version: 550.54.14    CUDA Version: 12.4  |\n"
)
CUDA_12 = GPURuntime("PyTorch", True, "install a build", "12.6")


def package(name: str, semver: Optional[str], optional: bool = False) -> PIP_Dependency:
    return PIP_Dependency(
        name=name, friendly_name=name.title(), semver=semver, optional=optional
    )


def driver(monkeypatch: Any, cuda: Optional[str]) -> None:
    monkeypatch.setattr(
        Hardware,
        "nvidia_driver",
        lambda: {"driver_version": "550.54.14", "cuda_version": cuda},
    )


class TestDriver:
    def test_the_header_names_the_driver_and_its_cuda(self):
        assert Hardware.parse_nvidia_driver(HEADER) == {
            "driver_version": "550.54.14",
            "cuda_version": "12.4",
        }

    def test_the_newer_header(self):
        found = Hardware.parse_nvidia_driver(
            HEADER.replace("CUDA Version", "CUDA UMD Version")
        )
        assert found is not None and found["cuda_version"] == "12.4"

    def test_no_driver(self):
        assert Hardware.parse_nvidia_driver("couldn't communicate with it") is None


class TestPackages:
    def test_installed_and_new_enough(self):
        (found,) = package_requirements([package("pydantic", ">=2.0.0")])
        assert found.ok and found.found and found.install is None

    @pytest.mark.parametrize(
        "name, semver, message",
        [
            ("zephyrex-no-such-package", ">=1.0.0", "is not installed"),
            ("pydantic", ">=999.0.0", "too old"),
        ],
    )
    def test_missing_or_wrong_says_how_to_install_it(self, name, semver, message):
        (found,) = package_requirements([package(name, semver)])
        assert not found.ok and found.required
        assert found.message is not None and message in found.message
        assert found.install == f'pip install "{name}{semver}"'


class TestGPU:
    @pytest.mark.parametrize(
        "cuda, ok", [("12.4", True), ("13.0", True), ("11.8", False), (None, True)]
    )
    def test_the_drivers_major_version_decides(self, monkeypatch, cuda, ok):
        driver(monkeypatch, cuda)
        assert gpu_requirement(CUDA_12, ["m"]).ok is ok

    def test_no_driver_and_no_gpu_build(self, monkeypatch):
        monkeypatch.setattr(Hardware, "nvidia_driver", lambda: None)
        absent = gpu_requirement(CUDA_12)
        assert not absent.ok and "nvidia.com" in (absent.install or "")
        cpu = gpu_requirement(GPURuntime("PyTorch", False, "install a build"))
        assert not cpu.ok and cpu.install == "install a build"

    def test_required_once_a_model_uses_it(self, monkeypatch):
        monkeypatch.setattr(Hardware, "nvidia_driver", lambda: None)
        assert not gpu_requirement(CUDA_12).required
        assert gpu_requirement(CUDA_12, ["b", "a"]).used_by == ["a", "b"]


class GPUModel(AbstractLocalAIProvider):
    name: ClassVar[str] = "gpu_model_test"

    @classmethod
    def load_model(cls, instance: Any, directory: Any) -> Any:
        raise AssertionError("never loaded here")

    @classmethod
    def wants_gpu(cls, instance: Any) -> bool:
        return bool(instance.gpu)

    @classmethod
    def gpu_runtime(cls) -> Optional[GPURuntime]:
        return CUDA_12


def extension(monkeypatch: Any, packages: List[PIP_Dependency], models: List[Any]):
    class Format(AbstractLocalAIExtension):
        dependencies: ClassVar[Dependencies] = Dependencies(list(packages))

    monkeypatch.setattr(Format, "_local_providers", classmethod(lambda c: [GPUModel]))
    monkeypatch.setattr(
        Format,
        "_visible_models",
        classmethod(lambda c, requester_id: [(GPUModel, m, {}) for m in models]),
    )
    return Format


class TestExtension:
    def test_a_missing_package_stops_the_boot(self, monkeypatch):
        logged: List[str] = []
        monkeypatch.setattr(
            LocalAI.logger, "error", lambda text, *a: logged.append(text % a)
        )
        broken = extension(monkeypatch, [package("zephyrex-no-such", ">=1.0.0")], [])
        assert broken.on_initialize() is False
        assert 'pip install "zephyrex-no-such>=1.0.0"' in logged[0]

    def test_an_optional_one_does_not(self, monkeypatch):
        missing = package("zephyrex-no-such", None, optional=True)
        assert extension(monkeypatch, [missing], []).on_initialize() is True

    @pytest.mark.parametrize("gpu, ok", [(True, False), (False, True)])
    async def test_the_gpu_counts_once_a_model_is_set_to_it(self, monkeypatch, gpu, ok):
        monkeypatch.setattr(Hardware, "nvidia_driver", lambda: None)
        model = SimpleNamespace(name="big", gpu=gpu)
        found: Dict[str, Any] = await extension(
            monkeypatch, [package("pydantic", None)], [model]
        ).check_requirements("u1")
        assert found["ok"] is ok
        checked = {r["name"]: r for r in found["requirements"]}
        assert checked["pydantic"]["ok"] and not checked["gpu"]["ok"]
        assert checked["gpu"]["used_by"] == (["big"] if gpu else [])


class CudaModel(AbstractTorchProvider):
    """A PyTorch provider on ``cuda`` whose runtime is a stand-in, so torch
    is not imported."""

    name: ClassVar[str] = "cuda_model_test"

    @classmethod
    def load_model(cls, instance: Any, directory: Any) -> Any:
        raise AssertionError("never loaded here")

    @classmethod
    def setting(cls, instance: Any, key: str) -> Optional[str]:
        return "cuda:0" if key == "device" else None

    @classmethod
    def gpu_runtime(cls) -> Optional[GPURuntime]:
        return CUDA_12


async def test_an_unusable_gpu_is_refused_before_the_download(monkeypatch):
    async def download(instance: Any) -> Any:
        raise AssertionError("downloaded for a model that cannot run")

    monkeypatch.setattr(Hardware, "nvidia_driver", lambda: None)
    monkeypatch.setattr(CudaModel, "ensure_files", download)
    model: Any = SimpleNamespace(id="no-gpu", name="big")
    with pytest.raises(PermanentExternalError, match="can't run on the GPU"):
        await CudaModel.load(model)

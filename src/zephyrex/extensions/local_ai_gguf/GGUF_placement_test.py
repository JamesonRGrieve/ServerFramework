# SPDX-License-Identifier: AGPL-3.0-or-later
"""What llama.cpp is told of the GPUs for an instance's ``gpu_layers`` and
``gpu_split`` (AGInYourPC #19). llama.cpp and the GPUs are stand-ins: a test
server has neither a GPU nor a model large enough to need one."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import pytest

from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.local_ai_gguf import GGUF
from zephyrex.extensions.local_ai_gguf.PRV_GGUF_Chat import PRV_GGUF_Chat

GIB = 1024**3
FILE_BYTES = 4096
METADATA = {"general.architecture": "llama", "llama.block_count": "3"}

Load = Callable[..., Dict[str, Any]]


@pytest.fixture
def gpus(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    monkeypatch.delenv("CUDA_DEVICE_ORDER", raising=False)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    found = [
        {"index": 0, "name": "RTX 3090", "memory_free_bytes": 8 * GIB},
        {"index": 1, "name": "RTX 3090", "memory_free_bytes": 8 * GIB},
    ]
    monkeypatch.setattr(GGUF, "nvidia_gpus", lambda: found)
    return found


@pytest.fixture
def bindings(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    calls: List[Dict[str, Any]] = []

    class Llama:
        metadata = METADATA

        def __init__(self, **arguments: Any) -> None:
            calls.append(arguments)

        def close(self) -> None:
            pass

    found = SimpleNamespace(
        Llama=Llama, calls=calls, llama_supports_gpu_offload=lambda: True
    )
    monkeypatch.setattr(GGUF, "llama_cpp", lambda: found)
    return found


@pytest.fixture
def load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bindings: SimpleNamespace
) -> Load:
    """Load a model with the given settings; what llama.cpp was told."""
    (tmp_path / "model.gguf").write_bytes(b"0" * FILE_BYTES)

    def _load(**chosen: str) -> Dict[str, Any]:
        values = {
            "repo": "test/model",
            "revision": "0" * 40,
            "files": json.dumps({"model.gguf": "0" * 64}),
            **chosen,
        }
        monkeypatch.setattr(
            PRV_GGUF_Chat, "setting", lambda instance, key: values.get(key)
        )
        instance: Any = SimpleNamespace(id="model", name="model")
        PRV_GGUF_Chat.load_model(instance, tmp_path)
        told: Dict[str, Any] = bindings.calls[-1]
        assert "vocab_only" not in told
        return told

    return _load


def test_the_layers_and_split_an_instance_sets(load, gpus):
    told = load(gpu_layers="20", gpu_split="3,1")
    assert (told["n_gpu_layers"], told["tensor_split"]) == (20, [3.0, 1.0])
    told = load()
    assert (told["n_gpu_layers"], told["tensor_split"]) == (0, None)


def test_auto_layers_are_split_by_free_memory(load, gpus, bindings):
    told = load(gpu_layers="auto")
    assert (told["n_gpu_layers"], told["tensor_split"]) == (4, [2, 2])
    assert bindings.calls[0]["vocab_only"] is True
    gpus[0]["memory_free_bytes"] = 0
    told = load(gpu_layers="auto")
    assert (told["n_gpu_layers"], told["tensor_split"]) == (4, [0, 4])


def test_auto_without_a_usable_gpu_runs_on_the_cpu(load, gpus, bindings):
    bindings.llama_supports_gpu_offload = lambda: False
    assert load(gpu_layers="auto")["n_gpu_layers"] == 0
    bindings.llama_supports_gpu_offload = lambda: True
    gpus.clear()
    told = load(gpu_layers="auto")
    assert (told["n_gpu_layers"], told["tensor_split"]) == (0, None)


def test_auto_with_a_model_that_hides_its_layers(load, gpus, bindings):
    bindings.Llama.metadata = {}
    assert load(gpu_layers="auto")["n_gpu_layers"] == 0


@pytest.mark.parametrize(
    "chosen, said",
    [
        ({"gpu_layers": "auto", "gpu_split": "1,1"}, "not auto"),
        ({"gpu_layers": "9", "gpu_split": "half"}, "a share per GPU"),
        ({"gpu_layers": "many"}, "whole number"),
    ],
)
def test_settings_that_say_nothing_useful(load, gpus, chosen, said):
    with pytest.raises(BaseExternalError, match=said):
        load(**chosen)


def test_unlike_gpus_say_what_to_set(load, gpus):
    gpus[1]["name"] = "GTX 1080"
    with pytest.raises(BaseExternalError, match="CUDA_DEVICE_ORDER=PCI_BUS_ID"):
        load(gpu_layers="auto")

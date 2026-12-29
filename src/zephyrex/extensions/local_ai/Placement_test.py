# SPDX-License-Identifier: AGPL-3.0-or-later
"""Fitting a model's layers to the memory GPUs have free (AGInYourPC #19)."""

import threading
from typing import Any, Dict, List

import pytest

from zephyrex.extensions.local_ai.LocalModels import LoadedModels
from zephyrex.extensions.local_ai.Placement import (
    MARGIN_BYTES,
    Placement,
    UnknownGPUOrder,
    checked_split,
    fit,
    gguf_layers,
    in_cuda_order,
    usable_bytes,
)

GIB = 1024**3


def gpu(index: int, name: str = "RTX 3090") -> Dict[str, Any]:
    return {"index": index, "name": name, "memory_free_bytes": 24 * GIB}


@pytest.fixture(autouse=True)
def _no_cuda_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CUDA_DEVICE_ORDER", raising=False)
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)


def test_a_margin_is_left_free():
    assert usable_bytes(10 * GIB) == 9 * GIB - MARGIN_BYTES
    assert usable_bytes(MARGIN_BYTES) == 0


def test_a_model_that_fits_goes_on_whole():
    assert fit(33, GIB // 4, [24 * GIB]) == Placement(33, (33,))


def test_only_the_layers_that_fit_are_placed():
    # 10 GiB free leaves 8.5 usable.
    assert fit(33, GIB, [10 * GIB]) == Placement(8, (8,))


@pytest.mark.parametrize("free", [[], [0], [GIB // 2, GIB // 2]])
def test_no_room_means_the_cpu(free: List[int]):
    assert fit(33, GIB, free).gpu_layers == 0


@pytest.mark.parametrize("layers", range(1, 40))
def test_no_gpu_gets_more_than_it_has_room_for(layers: int):
    free = [24 * GIB, 10 * GIB, 0]
    placed = fit(layers, GIB, free)
    assert sum(placed.shares) == placed.gpu_layers <= layers
    for share, memory in zip(placed.shares, free):
        assert share * GIB <= usable_bytes(memory)


def test_a_gguf_models_layers_and_their_size():
    metadata = {
        "general.architecture": "llama",
        "llama.block_count": "31",
        "llama.embedding_length": "4096",
        "llama.attention.head_count": "32",
        "llama.attention.head_count_kv": "8",
    }
    # The cache: keys and values, 1024 wide, 2 bytes each, per token.
    assert gguf_layers(metadata, 32 * GIB, 1000) == (32, GIB + 1000 * 1024 * 4)
    # A smaller cache, and one kept off the GPU.
    assert gguf_layers(metadata, 32 * GIB, 1000, 0.5) == (32, GIB + 1000 * 1024)
    assert gguf_layers(metadata, 32 * GIB, 1000, 0) == (32, GIB)
    assert gguf_layers({"general.architecture": "llama"}, GIB, 1000) is None


def test_like_gpus_keep_their_order():
    assert in_cuda_order([gpu(0), gpu(1)]) == [gpu(0), gpu(1)]


def test_unlike_gpus_need_the_bus_order(monkeypatch: pytest.MonkeyPatch):
    unlike = [gpu(0, "GTX 1080"), gpu(1)]
    with pytest.raises(UnknownGPUOrder, match="CUDA_DEVICE_ORDER=PCI_BUS_ID"):
        in_cuda_order(unlike)
    monkeypatch.setenv("CUDA_DEVICE_ORDER", "PCI_BUS_ID")
    assert in_cuda_order(unlike) == unlike


def test_only_the_visible_gpus_in_the_order_given(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2,0")
    assert in_cuda_order([gpu(0), gpu(1), gpu(2)]) == [gpu(2), gpu(0)]
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    assert in_cuda_order([gpu(0)]) == []
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "GPU-8932f937")
    with pytest.raises(UnknownGPUOrder, match="CUDA_VISIBLE_DEVICES"):
        in_cuda_order([gpu(0)])


def test_a_written_split():
    assert checked_split("3, 1") == (3.0, 1.0)
    for wrong in ("", "a,b", "0,0", "-1,2", "nan,1", "inf,1"):
        with pytest.raises(ValueError):
            checked_split(wrong)


def test_a_model_on_its_way_into_memory_is_loading():
    models = LoadedModels()
    started, finish = threading.Event(), threading.Event()

    def load() -> str:
        started.set()
        assert finish.wait(10)
        return "model"

    assert not models.is_loading("a")
    thread = threading.Thread(
        target=models.load, args=("a", "a", "test", load, lambda value: None)
    )
    thread.start()
    try:
        assert started.wait(10)
        assert models.is_loading("a") and models.get("a") is None
        assert not models.is_loading("b")
    finally:
        finish.set()
        thread.join(10)
    assert not models.is_loading("a") and models.get("a") is not None

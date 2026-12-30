# SPDX-License-Identifier: AGPL-3.0-or-later
"""The device a PyTorch model runs on: ``auto`` by the memory free now
(AGInYourPC #26), and AMD and Intel cards by PyTorch's names for them (#21,
#22). The cards are stand-ins: a test server has none."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest

from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.local_ai_torch import PRV_Torch_TextGeneration as TextModule
from zephyrex.extensions.local_ai_torch import Torch
from zephyrex.extensions.local_ai_torch.PRV_Torch_Embedding import PRV_Torch_Embedding

GIB = 1024**3
MODEL: Any = SimpleNamespace(id="model", name="model")


def choose(monkeypatch: pytest.MonkeyPatch, **chosen: str) -> None:
    def setting(instance: Any, key: str) -> Optional[str]:
        return chosen.get(key)

    monkeypatch.setattr(PRV_Torch_Embedding, "setting", setting)


def weights(directory: Path, tensors: Dict[str, Any]) -> None:
    header = json.dumps(tensors).encode()
    (directory / "model.safetensors").write_bytes(
        len(header).to_bytes(8, "little") + header
    )


def test_a_models_size_is_that_of_the_precision_it_is_loaded_in(tmp_path: Path) -> None:
    weights(
        tmp_path,
        {
            "__metadata__": {"format": "pt"},
            "layer": {"dtype": "F16", "shape": [10, 10], "data_offsets": [0, 200]},
            "scale": {"dtype": "BF16", "shape": [], "data_offsets": [200, 202]},
            "ids": {"dtype": "I64", "shape": [4], "data_offsets": [202, 234]},
        },
    )
    assert Torch.weights_bytes(tmp_path, 4) == 400 + 4 + 32
    assert Torch.weights_bytes(tmp_path, 2) == 200 + 2 + 32


def test_a_file_that_is_no_model_is_refused(tmp_path: Path) -> None:
    (tmp_path / "model.safetensors").write_bytes(b"\xff" * 16)
    with pytest.raises(ValueError, match="not a safetensors file"):
        Torch.weights_bytes(tmp_path, 4)


@pytest.mark.parametrize(
    "header",
    [
        b"not json",
        b"\xff\xfe",
        b"[1]",
        b'{"layer": 3}',
        b'{"layer": {"dtype": "F16"}}',
        b'{"layer": {"dtype": "I64", "shape": [1], "data_offsets": [0]}}',
        b'{"layer": {"dtype": "F16", "shape": 3, "data_offsets": [0, 2]}}',
    ],
)
def test_a_header_that_says_nothing_usable_is_refused(
    tmp_path: Path, header: bytes
) -> None:
    (tmp_path / "model.safetensors").write_bytes(
        len(header).to_bytes(8, "little") + header
    )
    with pytest.raises(ValueError, match="model.safetensors is not a safetensors"):
        Torch.weights_bytes(tmp_path, 4)


def test_a_header_too_long_for_the_format_is_not_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    weights(tmp_path, {})
    monkeypatch.setattr(Torch, "MAX_HEADER_BYTES", 1)
    with pytest.raises(ValueError, match="not a safetensors file"):
        Torch.weights_bytes(tmp_path, 4)


def test_auto_takes_the_roomiest_card_or_the_cpu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    weights(
        tmp_path,
        {"layer": {"dtype": "F16", "shape": [GIB], "data_offsets": [0, 2 * GIB]}},
    )
    free = {"cuda:0": 4 * GIB, "cuda:1": 6 * GIB}
    monkeypatch.setattr(Torch, "free_cards", lambda module: free)
    choose(monkeypatch, device="auto", dtype="float16")
    assert str(PRV_Torch_Embedding.device(MODEL, tmp_path)) == "cuda:1"
    # Twice the size in full precision: 4 GiB, and 6 GiB less its margin holds it.
    choose(monkeypatch, device="auto")
    assert str(PRV_Torch_Embedding.device(MODEL, tmp_path)) == "cuda:1"
    free["cuda:1"] = 4 * GIB
    assert str(PRV_Torch_Embedding.device(MODEL, tmp_path)) == "cpu"
    assert PRV_Torch_Embedding.wants_gpu(MODEL) is False


def sized(**more: Any) -> Any:
    """A model of 2 layers and 4 heads of 8, with 2 of them kept."""
    text = SimpleNamespace(
        num_hidden_layers=2,
        num_attention_heads=4,
        num_key_value_heads=2,
        hidden_size=32,
        **more,
    )
    return SimpleNamespace(get_text_config=lambda decoder: text)


def test_what_reading_a_text_takes() -> None:
    # A key and a value, 2 layers, 2 heads of 8, 10 tokens, half precision.
    assert Torch.cache_bytes(sized(), 10, 1, 2) == 2 * 2 * 2 * 8 * 10 * 2
    assert Torch.cache_bytes(sized(), 10, 16, 2) == 16 * 1280
    assert Torch.cache_bytes(sized(head_dim=16), 10, 1, 2) == 2 * 1280
    # A layer that looks back 4 tokens keeps 4; one of another kind, none.
    kinds = ["full_attention", "sliding_attention"]
    mixed = sized(layer_types=kinds, sliding_window=4)
    assert Torch.cache_bytes(mixed, 10, 1, 2) == 2 * 2 * 8 * (10 + 4) * 2
    other = sized(layer_types=["full_attention", "mamba"])
    assert Torch.cache_bytes(other, 10, 1, 2) == 640
    silent = SimpleNamespace(get_text_config=lambda decoder: SimpleNamespace())
    assert Torch.cache_bytes(silent, 10, 1, 2) is None


def test_what_a_device_has_free(monkeypatch: pytest.MonkeyPatch) -> None:
    card = SimpleNamespace(
        mem_get_info=lambda device: (100, 1000),
        memory_reserved=lambda device: 50,
        memory_allocated=lambda device: 20,
    )
    module = SimpleNamespace(cuda=card, xpu=SimpleNamespace())
    monkeypatch.setattr(Torch, "available_memory", lambda: 7)
    # What PyTorch keeps for itself and does not use is free to it.
    assert Torch.free_bytes(module, SimpleNamespace(type="cuda")) == 130
    assert Torch.free_bytes(module, SimpleNamespace(type="xpu")) is None
    assert Torch.free_bytes(module, SimpleNamespace(type="cpu")) == 7


def test_beams_that_would_not_fit_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(TextModule, "free_bytes", lambda torch, device: 2 * GIB)
    model = SimpleNamespace(
        config=sized(), device="cpu", dtype=SimpleNamespace(itemsize=4)
    )

    def answer(beams: int, **more: Any) -> None:
        chosen = {"num_beams": beams, **more}
        TextModule.check_room(TextModule.TextModel(model, None, chosen, True), 1 << 20)

    answer(1)
    with pytest.raises(BaseExternalError, match="16 beams"):
        answer(16)
    # A quarter of the memory in 8 bits.
    answer(16, cache_implementation="quantized")


@pytest.mark.parametrize("config, free", [(None, 2 * GIB), (sized(), None)])
def test_what_cannot_be_measured_gets_no_beams(
    monkeypatch: pytest.MonkeyPatch, config: Any, free: Optional[int]
) -> None:
    monkeypatch.setattr(TextModule, "free_bytes", lambda torch, device: free)
    silent = SimpleNamespace(get_text_config=lambda decoder: SimpleNamespace())
    model = SimpleNamespace(
        config=config or silent, device="cpu", dtype=SimpleNamespace(itemsize=4)
    )
    text_model = TextModule.TextModel(model, None, {"num_beams": 2}, True)
    with pytest.raises(BaseExternalError, match="does not say"):
        TextModule.check_room(text_model, 10)


def test_the_cards_pytorch_can_use() -> None:
    def cards(*free: int) -> SimpleNamespace:
        return SimpleNamespace(
            is_available=lambda: bool(free),
            device_count=lambda: len(free),
            mem_get_info=lambda number: (free[number], 24 * GIB),
        )

    def silent(number: int) -> Any:
        raise RuntimeError("this card does not say")

    intel = cards(3)
    module = SimpleNamespace(cuda=cards(1, 2), xpu=intel)
    assert Torch.free_cards(module) == {"cuda:0": 1, "cuda:1": 2, "xpu:0": 3}
    intel.mem_get_info = silent
    assert Torch.free_cards(module) == {"cuda:0": 1, "cuda:1": 2}
    assert Torch.free_cards(SimpleNamespace(cuda=cards())) == {}


@pytest.mark.parametrize("device", ["xpu", "xpu:1", "cuda:0"])
def test_a_named_card_is_asked_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, device: str
) -> None:
    choose(monkeypatch, device=device)
    assert PRV_Torch_Embedding.wants_gpu(MODEL) is True
    assert str(PRV_Torch_Embedding.device(MODEL, tmp_path)) == device


def test_an_unknown_device_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    choose(monkeypatch, device="rocm")
    with pytest.raises(BaseExternalError):
        PRV_Torch_Embedding.device_name(MODEL)


@pytest.mark.parametrize("build", ["hip", "xpu"])
def test_an_amd_or_intel_build_can_use_a_gpu(
    monkeypatch: pytest.MonkeyPatch, build: str
) -> None:
    import torch

    for name in ("cuda", "hip", "xpu"):
        monkeypatch.setattr(torch.version, name, None, raising=False)
    runtime = PRV_Torch_Embedding.gpu_runtime()
    assert runtime is not None and runtime.supported is False
    monkeypatch.setattr(torch.version, build, "6.4")
    runtime = PRV_Torch_Embedding.gpu_runtime()
    assert runtime is not None and runtime.supported is True
    assert runtime.cuda is None

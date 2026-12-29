# SPDX-License-Identifier: AGPL-3.0-or-later
"""AMD and Intel cards read from the kernel's files (AGInYourPC #21, #22), and
the card a model goes on (AGInYourPC #26). The files are stand-ins laid out as
Linux lays them out: no server here has such a card to test on."""

from pathlib import Path
from typing import Any, Dict

import pytest

from zephyrex.extensions.local_ai.Hardware import drm_gpus
from zephyrex.extensions.local_ai.Placement import (
    AMD_CHOICES,
    UnknownGPUOrder,
    in_amd_order,
    roomiest,
    usable_bytes,
)

GIB = 1024**3


def card(root: Path, name: str, address: str, **files: str) -> None:
    """One card: its device's files, and the link to it in ``drm``."""
    device = root / "devices" / address
    device.mkdir(parents=True)
    for file, text in files.items():
        (device / file).write_text(f"{text}\n")
    entry = root / "drm" / name
    entry.mkdir(parents=True)
    (entry / "device").symlink_to(device)


def test_amd_and_intel_cards_by_their_place_on_the_bus(tmp_path: Path) -> None:
    card(
        tmp_path,
        "card0",
        "0000:0b:00.0",
        vendor="0x1002",
        device="0x744c",
        product_name="Radeon RX 7900 XTX",
        mem_info_vram_total=str(24 * GIB),
        mem_info_vram_used=str(4 * GIB),
    )
    card(
        tmp_path,
        "card1",
        "0000:03:00.0",
        vendor="0x1002",
        device="0x73bf",
        mem_info_vram_total=str(16 * GIB),
        mem_info_vram_used="0",
    )
    card(tmp_path, "card2", "0000:04:00.0", vendor="0x8086", device="0x56a0")
    card(tmp_path, "card3", "0000:05:00.0", vendor="0x10de", device="0x2684")
    (tmp_path / "drm" / "card0-DP-1").mkdir()
    (tmp_path / "drm" / "renderD128").mkdir()

    assert drm_gpus(tmp_path / "drm") == [
        {
            "index": 0,
            "name": "AMD GPU 0x73bf",
            "vendor": "amd",
            "memory_total_bytes": 16 * GIB,
            "memory_used_bytes": 0,
            "memory_free_bytes": 16 * GIB,
        },
        {
            "index": 0,
            "name": "Intel GPU 0x56a0",
            "vendor": "intel",
            "memory_total_bytes": None,
            "memory_used_bytes": None,
            "memory_free_bytes": None,
        },
        {
            "index": 1,
            "name": "Radeon RX 7900 XTX",
            "vendor": "amd",
            "memory_total_bytes": 24 * GIB,
            "memory_used_bytes": 4 * GIB,
            "memory_free_bytes": 20 * GIB,
        },
    ]


def test_a_server_without_such_files_has_no_card(tmp_path: Path) -> None:
    assert drm_gpus(tmp_path / "absent") == []


def amd(name: str = "Radeon") -> Dict[str, Any]:
    return {"name": name, "memory_free_bytes": 8 * GIB}


def test_amd_cards_are_split_among_only_when_their_order_is_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in AMD_CHOICES:
        monkeypatch.delenv(name, raising=False)
    assert in_amd_order([]) == []
    assert in_amd_order([amd(), amd()]) == [amd(), amd()]
    with pytest.raises(UnknownGPUOrder, match="gpu_split"):
        in_amd_order([amd(), amd("Instinct")])
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "1")
    assert in_amd_order([amd()]) == [amd()]
    with pytest.raises(UnknownGPUOrder):
        in_amd_order([amd(), amd()])


def test_a_model_goes_on_the_card_with_the_most_room() -> None:
    free = {"cuda:0": 8 * GIB, "cuda:1": 20 * GIB, "xpu:0": 12 * GIB}
    assert roomiest(4 * GIB, free) == "cuda:1"
    assert roomiest(usable_bytes(20 * GIB), free) == "cuda:1"
    assert roomiest(usable_bytes(20 * GIB) + 1, free) is None
    assert roomiest(1, {}) is None

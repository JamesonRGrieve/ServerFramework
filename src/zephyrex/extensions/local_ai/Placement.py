# SPDX-License-Identifier: AGPL-3.0-or-later
"""How much of a model goes on the GPUs, and how it is split among them
(AGInYourPC #19): from the size of its layers and the memory each GPU has
free now, which already counts the models and programs running there.

A margin of each GPU's free memory is left alone: the runtime's own buffers
grow as it works, and free memory may be in pieces too small for a layer."""

import os
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

MARGIN_FRACTION = 0.1
MARGIN_BYTES = 512 * 1024**2
KV_BYTES_PER_VALUE = 2  # half precision, what llama.cpp keeps by default


# Held from measuring free memory until the model is loaded, so two models
# loading at once, of any format, never both count on the same memory.
PLACING = threading.Lock()
# What tells an AMD program which cards to use, by numbers of its own.
AMD_CHOICES = (
    "ROCR_VISIBLE_DEVICES",
    "HIP_VISIBLE_DEVICES",
    "GPU_DEVICE_ORDINAL",
    "GGML_VK_VISIBLE_DEVICES",
)


class UnknownGPUOrder(ValueError):
    """Which GPU is which can't be told, so a split could go to the wrong one."""


@dataclass(frozen=True)
class Placement:
    """Layers to put on the GPUs, and each GPU's share of them."""

    gpu_layers: int
    shares: Tuple[float, ...] = ()


def usable_bytes(free: int) -> int:
    return max(0, int(free * (1 - MARGIN_FRACTION)) - MARGIN_BYTES)


def fit(layers: int, layer_bytes: int, free: Sequence[int]) -> Placement:
    """As many of ``layers`` (each ``layer_bytes``) as the GPUs' ``free``
    bytes hold, given to each GPU by the room it has."""
    room = [usable_bytes(memory) // max(1, layer_bytes) for memory in free]
    placed = min(layers, sum(room))
    if placed <= 0:
        return Placement(0, tuple(0 for _ in free))
    shares = [placed * r // sum(room) for r in room]
    # What rounding down left over, to the GPUs with the most room to spare.
    for _ in range(placed - sum(shares)):
        roomiest = max(range(len(room)), key=lambda i: room[i] - shares[i])
        shares[roomiest] += 1
    return Placement(placed, tuple(shares))


def _count(metadata: Mapping[str, str], key: str) -> Optional[int]:
    value = metadata.get(f"{metadata.get('general.architecture')}.{key}", "")
    return int(value) if value.isdigit() and int(value) > 0 else None


def gguf_layers(
    metadata: Mapping[str, str],
    file_bytes: int,
    context: int,
    cache_value_bytes: float = KV_BYTES_PER_VALUE,
) -> Optional[Tuple[int, int]]:
    """A GGUF model's layers (its output layer counted as one, as llama.cpp
    does) and the bytes each needs on the GPU, its share of the context's
    cache included at ``cache_value_bytes`` a value (0: kept in the server's
    memory); None when its metadata does not say how many it has."""
    blocks = _count(metadata, "block_count")
    if blocks is None:
        return None
    width = _count(metadata, "embedding_length") or 0
    heads = _count(metadata, "attention.head_count")
    kv_heads = _count(metadata, "attention.head_count_kv")
    if heads and kv_heads:
        width = width * kv_heads // heads
    cache = int(2 * context * width * cache_value_bytes)
    return blocks + 1, file_bytes // (blocks + 1) + cache


def in_cuda_order(gpus: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``gpus`` (as ``nvidia-smi`` numbers them, by bus) in the order a CUDA
    program numbers them. CUDA puts the fastest first unless told to go by
    bus, so unlike GPUs need ``CUDA_DEVICE_ORDER=PCI_BUS_ID``."""
    by_bus = os.environ.get("CUDA_DEVICE_ORDER") == "PCI_BUS_ID"
    if not by_bus and len({gpu["name"] for gpu in gpus}) > 1:
        raise UnknownGPUOrder(
            "this server's GPUs differ: set CUDA_DEVICE_ORDER=PCI_BUS_ID, so "
            "a model is split among them in the right order"
        )
    chosen = os.environ.get("CUDA_VISIBLE_DEVICES")
    if chosen is None:
        return gpus
    names = [name.strip() for name in chosen.split(",") if name.strip()]
    by_index = {str(gpu["index"]): gpu for gpu in gpus}
    if any(name not in by_index for name in names):
        raise UnknownGPUOrder(
            "CUDA_VISIBLE_DEVICES must list GPUs by nvidia-smi's numbers"
        )
    return [by_index[name] for name in names]


def in_amd_order(gpus: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """AMD ``gpus`` (by bus) in the order a program numbers them, which is
    known only of cards all alike with none chosen."""
    if len(gpus) > 1 and (
        len({gpu["name"] for gpu in gpus}) > 1
        or any(os.environ.get(name) is not None for name in AMD_CHOICES)
    ):
        raise UnknownGPUOrder(
            "which of this server's AMD GPUs is which can't be told: set "
            "gpu_layers to a number, and gpu_split to share them out"
        )
    return gpus


def roomiest(needed: int, free: Mapping[str, int]) -> Optional[str]:
    """The card of ``free`` (each one's free bytes) with the most room, if
    it holds ``needed`` bytes; None when none does. The one with the most
    room, not the tightest fit, so models spread over the cards."""
    if not free:
        return None
    best = max(free, key=lambda card: free[card])
    return best if usable_bytes(free[best]) >= needed else None


def checked_split(value: str) -> Tuple[float, ...]:
    """A split written as numbers, one per GPU (``3,1``: three quarters on
    the first)."""
    shares = tuple(float(part) for part in value.split(","))
    if not all(0 <= share < float("inf") for share in shares) or not any(shares):
        raise ValueError("each share is 0 or more, and one is above 0")
    return shares

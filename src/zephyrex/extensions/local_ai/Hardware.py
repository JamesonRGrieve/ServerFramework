# SPDX-License-Identifier: AGPL-3.0-or-later
"""What this server has to run models on: its processor, memory, and GPUs.

NVIDIA's are listed as ``nvidia-smi`` reports them, with their driver. AMD's
and Intel's are read from what Linux says of each card (``/sys/class/drm``),
which needs no tool of theirs installed. Its driver says how much memory an
AMD card has and uses; Intel's say no such thing there, so that is None."""

import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil

GPU_QUERY_TIMEOUT_SECONDS = 10
BYTES_PER_MIB = 1024 * 1024
_GPU_FIELDS = "index,name,memory.total,memory.used,memory.free"
_DRIVER_VERSION = re.compile(r"Driver Version:\s*(\d+(?:\.\d+)*)")
_CUDA_VERSION = re.compile(r"CUDA(?: UMD)? Version:\s*(\d+(?:\.\d+)*)")


def parse_nvidia_smi(output: str) -> List[Dict[str, Any]]:
    """``nvidia-smi --query-gpu=<_GPU_FIELDS> --format=csv,noheader,nounits``
    output as one entry per GPU, memory in bytes."""
    gpus = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 5 or not parts[0].isdigit():
            continue
        index, name, total, used, free = parts
        try:
            memory = [int(float(v) * BYTES_PER_MIB) for v in (total, used, free)]
        except ValueError:
            continue
        gpus.append(
            {
                "index": int(index),
                "name": name,
                "vendor": "nvidia",
                "memory_total_bytes": memory[0],
                "memory_used_bytes": memory[1],
                "memory_free_bytes": memory[2],
            }
        )
    return gpus


def parse_nvidia_driver(output: str) -> Optional[Dict[str, Optional[str]]]:
    """The driver's version and the newest CUDA version it supports, from
    the header plain ``nvidia-smi`` prints; None when it names no driver."""
    driver = _DRIVER_VERSION.search(output)
    if driver is None:
        return None
    cuda = _CUDA_VERSION.search(output)
    return {
        "driver_version": driver.group(1),
        "cuda_version": cuda.group(1) if cuda else None,
    }


def _nvidia_smi(*arguments: str) -> str:
    """What ``nvidia-smi`` prints; nothing when it is absent or fails (it
    does when the driver is not running)."""
    tool = shutil.which("nvidia-smi")
    if tool is None:
        return ""
    try:
        result = subprocess.run(
            [tool, *arguments],
            capture_output=True,
            text=True,
            timeout=GPU_QUERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def nvidia_gpus() -> List[Dict[str, Any]]:
    return parse_nvidia_smi(
        _nvidia_smi(f"--query-gpu={_GPU_FIELDS}", "--format=csv,noheader,nounits")
    )


DRM_CARDS = Path("/sys/class/drm")
_CARD = re.compile(r"card\d+")
_PCI_VENDORS = {"0x1002": "amd", "0x8086": "intel"}


def _said(path: Path) -> Optional[str]:
    """What one of the kernel's files says; None when it isn't there."""
    try:
        return path.read_text().strip() or None
    except (OSError, UnicodeDecodeError):
        return None


def _bytes_said(path: Path) -> Optional[int]:
    said = _said(path)
    return int(said) if said is not None and said.isdigit() else None


def _bus_address(device: Path) -> str:
    return os.path.basename(os.path.realpath(device))


def drm_gpus(cards: Optional[Path] = None) -> List[Dict[str, Any]]:
    """The AMD and Intel GPUs here, by their place on the bus, each vendor's
    numbered from 0 as its own tools do."""
    root = DRM_CARDS if cards is None else cards
    try:
        # A card's connectors (card0-DP-1) are listed beside it.
        found = [entry for entry in root.iterdir() if _CARD.fullmatch(entry.name)]
    except OSError:
        return []
    devices = sorted((entry / "device" for entry in found), key=_bus_address)
    counted = {vendor: 0 for vendor in _PCI_VENDORS.values()}
    gpus: List[Dict[str, Any]] = []
    for device in devices:
        vendor = _PCI_VENDORS.get(_said(device / "vendor") or "")
        if vendor is None:
            continue
        total = _bytes_said(device / "mem_info_vram_total")
        used = _bytes_said(device / "mem_info_vram_used")
        model = _said(device / "device") or "unknown"
        gpus.append(
            {
                "index": counted[vendor],
                "name": _said(device / "product_name")
                or f"{'AMD' if vendor == 'amd' else 'Intel'} GPU {model}",
                "vendor": vendor,
                "memory_total_bytes": total,
                "memory_used_bytes": used,
                "memory_free_bytes": (
                    None if total is None or used is None else max(0, total - used)
                ),
            }
        )
        counted[vendor] += 1
    return gpus


def nvidia_driver() -> Optional[Dict[str, Optional[str]]]:
    """The NVIDIA driver running here (see :func:`parse_nvidia_driver`)."""
    return parse_nvidia_driver(_nvidia_smi())


def available_memory() -> int:
    """The bytes a program could take now without the server swapping."""
    return int(psutil.virtual_memory().available)


def detect() -> Dict[str, Any]:
    memory = psutil.virtual_memory()
    return {
        "machine": platform.machine(),
        "system": platform.system(),
        "cpu_count": os.cpu_count() or 0,
        "physical_cpu_count": psutil.cpu_count(logical=False) or 0,
        "memory_total_bytes": memory.total,
        "memory_available_bytes": memory.available,
        "gpus": nvidia_gpus() + drm_gpus(),
        "nvidia_driver": nvidia_driver(),
    }

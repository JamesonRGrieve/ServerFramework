# SPDX-License-Identifier: AGPL-3.0-or-later
"""How many uvicorn workers to run when the deployment does not say.

One worker is one Python process, and one Python process does at most about
one core of Python work (the GIL): a server on eight cores running one
worker leaves seven idle while its requests queue. So the default is the
number of cores this process may really use: the CPUs its affinity allows,
lowered to the CPU quota of its cgroup (a container limited to 2.5 CPUs gets
3), never the host's whole thread count.

``UVICORN_WORKERS`` overrides it. Without ``VALKEY_URI`` the default stays 1:
the rate limiter, event bus, advisory locks and replay cache are then
in-memory and per process, so a second worker would not see the first one's
events (a room's live messages among them).
"""

import math
import os
from pathlib import Path
from typing import Callable, Optional, Set

CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_SELF_CGROUP = Path("/proc/self/cgroup")


def _affinity_cpus() -> int:
    getaffinity: Optional[Callable[[int], Set[int]]] = getattr(
        os, "sched_getaffinity", None
    )
    if getaffinity is not None:
        return len(getaffinity(0))
    return os.cpu_count() or 1


def _quota_v2(directory: Path) -> Optional[float]:
    try:
        quota, period = (directory / "cpu.max").read_text().split()[:2]
    except (OSError, ValueError):
        return None
    if quota == "max" or float(period) <= 0:
        return None
    return float(quota) / float(period)


def _quota_v1(directory: Path) -> Optional[float]:
    try:
        quota = float((directory / "cpu.cfs_quota_us").read_text())
        period = float((directory / "cpu.cfs_period_us").read_text())
    except (OSError, ValueError):
        return None
    if quota <= 0 or period <= 0:
        return None
    return quota / period


def _cgroup_directories(root: Path, proc_cgroup: Path) -> list[Path]:
    """The process's cgroup directories, its own first, then each parent
    up to the root: a limit set on any of them applies."""
    try:
        lines = proc_cgroup.read_text().splitlines()
    except OSError:
        return [root]
    found: list[Path] = []
    for line in lines:
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, path = parts
        # cgroup v2 is "0::<path>"; v1's cpu controller is "<n>:cpu,cpuacct:<path>".
        if hierarchy == "0" and not controllers:
            base = root
        elif "cpu" in controllers.split(","):
            base = root / controllers
            if not base.exists():
                base = root / "cpu"
        else:
            continue
        here = base / path.lstrip("/")
        while True:
            found.append(here)
            if here == base or here.parent == here:
                break
            here = here.parent
    return found or [root]


def cgroup_cpu_quota(
    root: Path = CGROUP_ROOT, proc_cgroup: Path = PROC_SELF_CGROUP
) -> Optional[float]:
    """The tightest CPU quota on this process's cgroups, in CPUs, or None
    when none is set."""
    quotas = [
        quota
        for directory in _cgroup_directories(root, proc_cgroup)
        for quota in (_quota_v2(directory), _quota_v1(directory))
        if quota is not None
    ]
    return min(quotas) if quotas else None


def usable_cores(affinity: Optional[int] = None, quota: Optional[float] = None) -> int:
    """The cores this process may really use: its affinity, lowered to its
    cgroup's CPU quota (rounded up: 2.5 CPUs is 3 workers' worth)."""
    cores = _affinity_cpus() if affinity is None else affinity
    if quota is None:
        quota = cgroup_cpu_quota()
    if quota is not None:
        cores = min(cores, math.ceil(quota))
    return max(1, cores)


def default_workers(
    configured: str, shared_backends: bool, reload: bool, cores: int
) -> int:
    """The worker count: ``configured`` (UVICORN_WORKERS) when it is a
    positive number; 1 under reload (uvicorn runs one) or without shared
    backends (see the module doc); otherwise ``cores``."""
    raw = (configured or "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    if reload or not shared_backends:
        return 1
    return max(1, cores)

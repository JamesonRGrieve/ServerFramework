# SPDX-License-Identifier: AGPL-3.0-or-later
"""The default worker count: the cores this process may use, by its
affinity and its cgroup's CPU quota, never the host's whole thread count;
UVICORN_WORKERS overrides it, and without shared backends it stays 1."""

from pathlib import Path

import pytest

from zephyrex.lib.Workers import cgroup_cpu_quota, default_workers, usable_cores


def cgroup(tmp_path: Path, proc_line: str, files: dict) -> tuple:
    root = tmp_path / "cgroup"
    for relative, text in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    proc = tmp_path / "proc_cgroup"
    proc.write_text(proc_line + "\n")
    return root, proc


def test_a_v2_quota_on_the_process_cgroup(tmp_path):
    root, proc = cgroup(
        tmp_path, "0::/lxc/7103", {"lxc/7103/cpu.max": "250000 100000\n"}
    )
    assert cgroup_cpu_quota(root, proc) == 2.5


def test_a_parents_quota_applies_and_the_tightest_wins(tmp_path):
    root, proc = cgroup(
        tmp_path,
        "0::/lxc/7103/app",
        {
            "lxc/7103/app/cpu.max": "max 100000\n",
            "lxc/7103/cpu.max": "400000 100000\n",
            "lxc/cpu.max": "600000 100000\n",
        },
    )
    assert cgroup_cpu_quota(root, proc) == 4.0


def test_no_quota_is_none(tmp_path):
    root, proc = cgroup(tmp_path, "0::/", {"cpu.max": "max 100000\n"})
    assert cgroup_cpu_quota(root, proc) is None
    assert cgroup_cpu_quota(tmp_path / "absent", tmp_path / "absent") is None


def test_a_v1_quota(tmp_path):
    root, proc = cgroup(
        tmp_path,
        "4:cpu,cpuacct:/docker/abc",
        {
            "cpu,cpuacct/docker/abc/cpu.cfs_quota_us": "300000\n",
            "cpu,cpuacct/docker/abc/cpu.cfs_period_us": "100000\n",
        },
    )
    assert cgroup_cpu_quota(root, proc) == 3.0


def test_usable_cores_is_the_affinity_lowered_to_the_quota():
    assert usable_cores(affinity=48, quota=None) == 48
    assert usable_cores(affinity=48, quota=8.0) == 8
    assert usable_cores(affinity=48, quota=2.5) == 3
    assert usable_cores(affinity=4, quota=16.0) == 4
    assert usable_cores(affinity=8, quota=0.2) == 1


def test_this_process_has_at_least_one_core():
    assert usable_cores() >= 1


@pytest.mark.parametrize(
    "configured, shared, reload, expected",
    [
        ("", True, False, 8),
        ("3", True, False, 3),
        ("3", False, False, 3),
        ("", False, False, 1),
        ("", True, True, 1),
        ("0", True, False, 8),
        ("many", True, False, 8),
    ],
)
def test_the_default_worker_count(configured, shared, reload, expected):
    assert default_workers(configured, shared, reload, cores=8) == expected

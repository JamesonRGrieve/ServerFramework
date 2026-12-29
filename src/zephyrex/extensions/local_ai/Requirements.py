# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whether this server has what a model format needs (AGInYourPC #25): its
Python packages, and, for models set to run on the GPU, a build of the
runtime that can use one and an NVIDIA driver new enough for it. What is
missing says how to install it.

A missing package stops the app from booting: the formats import their
runtime on first use, so it would otherwise show only when a model is first
asked for. A GPU that can't be used stops the models set to use it, not the
app: which models do is data, changed while the app runs."""

from dataclasses import asdict, dataclass, field
from importlib import metadata
from typing import Any, Dict, Iterable, List, Optional

from zephyrex.extensions.local_ai import Hardware
from zephyrex.lib.Dependencies import PIP_Dependency

DRIVER_INSTALL = "Install NVIDIA's driver: https://www.nvidia.com/en-us/drivers/"


@dataclass(frozen=True)
class Requirement:
    """One thing a format needs, and how this server stands on it."""

    name: str
    ok: bool
    required: bool
    needed: str
    found: Optional[str] = None
    message: Optional[str] = None
    install: Optional[str] = None
    used_by: List[str] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GPURuntime:
    """What the installed build of a format's runtime can use: whether a GPU
    at all, and the CUDA version it was built for when it says."""

    package: str
    supported: bool
    install: str
    cuda: Optional[str] = None


def installed_version(package: str) -> Optional[str]:
    try:
        return metadata.version(package)
    except metadata.PackageNotFoundError:
        return None


def package_requirements(packages: Iterable[PIP_Dependency]) -> List[Requirement]:
    """Each declared package, checked against the version installed (read
    from its metadata: nothing is imported)."""
    found = []
    for package in packages:
        version = installed_version(package.name)
        ok = version is not None and package.is_satisfied()
        needed = f"{package.name}{package.semver or ''}"
        message = None
        if version is None:
            message = f"{package.friendly_name} is not installed"
        elif not ok:
            message = f"{package.friendly_name} {version} is too old or too new"
        found.append(
            Requirement(
                name=package.name,
                ok=ok,
                required=not package.optional,
                needed=needed,
                found=version,
                message=message,
                install=None if ok else f'pip install "{needed}"',
            )
        )
    return found


def _major(version: str) -> int:
    return int(version.split(".", 1)[0])


def gpu_requirement(runtime: GPURuntime, used_by: Iterable[str] = ()) -> Requirement:
    """Whether models can run on the GPU here; required once a model
    (``used_by``) is set to. A driver runs every CUDA version of a major
    version it supports, and of earlier ones, so only majors are compared."""
    users = sorted(used_by)
    needed = f"CUDA {runtime.cuda}" if runtime.cuda else "a GPU build"

    def answer(
        message: Optional[str], install: Optional[str], found: Optional[str]
    ) -> Requirement:
        return Requirement(
            name="gpu",
            ok=message is None,
            required=bool(users),
            needed=needed,
            found=found,
            message=message,
            install=install,
            used_by=users,
        )

    if not runtime.supported:
        return answer(
            f"the installed {runtime.package} can't use a GPU", runtime.install, None
        )
    if runtime.cuda is None:
        return answer(None, None, None)
    driver = Hardware.nvidia_driver()
    if driver is None:
        return answer("no working NVIDIA driver was found", DRIVER_INSTALL, None)
    supported = driver["cuda_version"]
    found = f"driver {driver['driver_version']}, CUDA {supported or 'unknown'}"
    if supported is not None and _major(supported) < _major(runtime.cuda):
        return answer(
            f"the NVIDIA driver supports CUDA {supported}, but "
            f"{runtime.package} was built for CUDA {runtime.cuda}",
            f"{DRIVER_INSTALL} (or a build for CUDA {supported})",
            found,
        )
    return answer(None, None, found)


def explain(missing: Iterable[Requirement]) -> str:
    """What is missing and how to install it, as one line."""
    return "; ".join(f"{r.message}. {r.install}" for r in missing)

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Public façade for the ZephyrexFrameworkServer package.

This module exposes a small, stable surface so consumers can write a thin
``main.py`` like::

    from zephyrex import run

    run(extensions="payment,auth_mfa", extensions_path="./my_extensions")

without depending on the layout of the internal ``lib``, ``logic``,
``database`` etc. packages. The façade is intentionally additive: it does
not replace ``app.py`` and does not touch any existing call site, so the
historical ``python app.py`` entry point keeps working unchanged.

Public-vs-internal contract (Item 68)
-------------------------------------
**Stable surface.** ``__all__`` (defined below) enumerates the symbols
that this package commits to as part of the documented public API.
Anything in ``__all__`` is covered by the framework's compatibility
guarantees — its signature and observable behavior will not change in
breaking ways within a major version.

**Internal modules.** Importing any symbol *not* in ``__all__`` —
including but not limited to ``zephyrex.lib``,
``zephyrex.logic``, ``zephyrex.database``,
``zephyrex.endpoints``, ``zephyrex.extensions``,
``zephyrex.sdk`` — is **at the consumer's own risk**. Those
modules are framework internals; their layout, naming, and signatures
may change between versions without prior notice. If you need a
primitive that is currently only reachable via an internal module,
open an issue against the framework so the primitive can be promoted
to the public surface (and to ``EXT.Contracts.md``, see Item 52)
rather than depending on the internal path.

**Type re-exports.** Type hints against framework-defined Pydantic
models (``UserModel.Create``, ``SessionModel``, …) currently require
importing from internal modules; a future ``zephyrex.types``
re-export module is on the roadmap (Item 68 follow-up). Until that
ships, type-hint imports from internal modules carry the same
"at your own risk" caveat as runtime imports.

**CI enforcement.** The framework's CI cross-checks ``__all__`` against
``EXT.Contracts.md`` (Item 52, when populated): a symbol is in
``zephyrex.__all__`` if and only if it has a corresponding
contract entry. Drift in either direction fails the build, so adding a
new public symbol forces a matching documented contract.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional, Sequence, Union

# Item 66 — the sys.path mutation that bridged the legacy top-level
# package layout (`lib/`, `logic/`, ...) is gone now that Item 60
# moved every package under ``zephyrex.*``. Imports resolve
# through the standard package machinery; consumers can run the
# framework from a zipapp or vendor it without surprise.

if TYPE_CHECKING:
    from zephyrex.app import build_app, instance

# ``build_app``/``instance`` are re-exported lazily: importing ``zephyrex.app``
# configures logging and the environment, which must not happen merely because
# some submodule (e.g. ``zephyrex.mypy_plugin``) was imported.
_LAZY_APP_EXPORTS = ("build_app", "instance")


def __getattr__(name: str) -> Any:
    if name in _LAZY_APP_EXPORTS:
        from zephyrex import app

        return getattr(app, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class ZephyrexError(Exception):
    """Base exception for all framework errors."""


class StartupError(ZephyrexError):
    """Raised when the framework fails to start."""


class ExtensionLoadError(ZephyrexError):
    """Raised when an extension fails to load."""


class RouterRegistrationError(ZephyrexError):
    """Raised when a router fails to register."""


__all__ = [
    "build_app",
    "get_framework_version",
    "instance",
    "run",
    "set_extensions_root",
    "ZephyrexError",
    "StartupError",
    "ExtensionLoadError",
    "RouterRegistrationError",
]


def get_framework_version() -> str:
    """Return the installed framework version from distribution metadata.

    Tries the ``zephyrex`` distribution first, then the legacy ``server``
    name, and falls back to ``"0.0.0"`` when neither is installed (e.g.
    running directly from a source checkout without ``pip install``).
    """
    try:
        from importlib.metadata import PackageNotFoundError, version as _pkg_version

        for _dist_name in ("zephyrex", "server"):
            try:
                return _pkg_version(_dist_name)
            except PackageNotFoundError:
                continue
    except ImportError:
        pass
    return "0.0.0"


def set_extensions_root(
    path: Optional[Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]]],
) -> None:
    """Configure the global extensions root.

    Equivalent to ``lib.Paths.set_extensions_root``; re-exported here so
    consumers don't need to know about internal modules.
    """
    from zephyrex.lib.Paths import set_extensions_root as _set_root

    _set_root(path)


KEEP_ALIVE_DEFAULT_SECONDS = 75
WORKER_HEALTHCHECK_DEFAULT_SECONDS = 30


def keep_alive_seconds() -> int:
    """``UVICORN_TIMEOUT_KEEP_ALIVE`` in seconds, else 75: longer than the
    idle timeouts of the proxies apps sit behind (Node's agents, nginx's 60 s
    upstream keepalive), so the proxy always drops an idle connection first."""
    from zephyrex.lib.Environment import env

    raw = (env("UVICORN_TIMEOUT_KEEP_ALIVE") or "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else KEEP_ALIVE_DEFAULT_SECONDS


def worker_healthcheck_seconds() -> int:
    """``UVICORN_TIMEOUT_WORKER_HEALTHCHECK`` in seconds, else 30. With
    several workers, uvicorn's supervisor pings each one and kills one that
    does not answer in time. At uvicorn's 5 s default a worker busy on
    CPU-heavy requests (the answer needs the GIL) was killed with every
    request it held (rpg-ai dev, 8 workers, 2026-12-04); a hung worker is
    still replaced, only later."""
    from zephyrex.lib.Environment import env

    raw = (env("UVICORN_TIMEOUT_WORKER_HEALTHCHECK") or "").strip()
    return (
        int(raw)
        if raw.isdigit() and int(raw) > 0
        else WORKER_HEALTHCHECK_DEFAULT_SECONDS
    )


def warn_if_forwarding_trusts_everyone(
    proxy_headers: bool, configured_allow_ips: Optional[Any] = None
) -> Optional[str]:
    """A WARNING (also returned) when uvicorn is to believe X-Forwarded-For
    from every peer (``FORWARDED_ALLOW_IPS`` ``*`` or a network of every
    address): any client could then choose the address the app sees. Not a
    refusal: a proxy in front may rewrite the header for every request."""
    if not proxy_headers:
        return None
    from zephyrex.lib.InboundSecurity import (
        forwarded_allow_ips,
        forwarded_allow_ips_hazard,
    )
    from zephyrex.lib.Logging import logger

    configured = configured_allow_ips
    if isinstance(configured, (list, tuple)):
        configured = ",".join(str(entry) for entry in configured)
    hazard = forwarded_allow_ips_hazard(
        forwarded_allow_ips(None if configured is None else str(configured))
    )
    if hazard:
        logger.warning(hazard)
    return hazard


def run(
    extensions: Optional[str] = None,
    extensions_path: Optional[
        Union[str, os.PathLike, Sequence[Union[str, os.PathLike]]]
    ] = None,
    host: str = "0.0.0.0",
    port: int = 1996,
    workers: Optional[int] = None,
    reload: Optional[bool] = None,
    log_level: Optional[str] = None,
    proxy_headers: bool = True,
    env_overrides: Optional[Dict[str, str]] = None,
    **uvicorn_kwargs: Any,
) -> None:
    """Boot the framework with uvicorn.

    This is the importable equivalent of running ``python app.py``: it
    pulls configuration from the same environment variables (``APP_NAME``,
    ``UVICORN_*``, ``LOG_LEVEL``, …) and ultimately calls
    ``uvicorn.run("app:instance", factory=True, …)``.

    Args:
        extensions: CSV string of extensions to load. If provided, sets
            ``APP_EXTENSIONS`` for this process.
        extensions_path: Filesystem location to discover extensions from.
            If provided, registered globally via ``set_extensions_root``.
        host, port, workers, reload, log_level, proxy_headers: Standard
            uvicorn knobs. ``None`` means "fall back to the value the
            existing ``app.py`` would have used".
        env_overrides: Additional environment variables to set before
            booting. Useful for one-shot configuration.
        **uvicorn_kwargs: Forwarded verbatim to ``uvicorn.run``.
    """
    if env_overrides:
        for key, value in env_overrides.items():
            os.environ[key] = str(value)

    if extensions is not None:
        os.environ["APP_EXTENSIONS"] = extensions

    if extensions_path is not None:
        # Several roots (a product composed with another) travel as one
        # os.pathsep-joined value, as EXTENSIONS_PATH is read back.
        if isinstance(extensions_path, (str, os.PathLike)):
            os.environ["EXTENSIONS_PATH"] = os.fspath(extensions_path)
        else:
            os.environ["EXTENSIONS_PATH"] = os.pathsep.join(
                os.fspath(root) for root in extensions_path
            )
        set_extensions_root(extensions_path)

    # Refresh the cached settings singleton so env() picks up the values
    # we just set (APP_EXTENSIONS, EXTENSIONS_PATH, any env_overrides).
    from zephyrex.lib.Environment import refresh_settings

    refresh_settings()

    import uvicorn

    from zephyrex.lib.Environment import env

    if reload is None:
        reload = env("UVICORN_RELOAD").lower() == "true"

    if workers is None:
        # UVICORN_WORKERS, else the cores this process may use (one Python
        # process does about one core of work): zephyrex.lib.Workers.
        from zephyrex.lib.Logging import logger
        from zephyrex.lib.Workers import default_workers, usable_cores

        workers = default_workers(
            env("UVICORN_WORKERS"),
            shared_backends=bool(env("VALKEY_URI").strip()),
            reload=reload,
            cores=usable_cores(),
        )
        logger.info("Starting %d uvicorn workers", workers)
    # Each worker sizes its database pools by the worker count
    # (zephyrex.database.PoolSizing), so it must see the count actually run.
    os.environ["UVICORN_WORKERS"] = str(workers)

    if log_level is None:
        env_log_level = env("LOG_LEVEL").lower()
        log_level = (
            env_log_level
            if env_log_level in {"info", "debug", "warning", "error", "critical"}
            else "info"
        )

    # A proxy in front (Next.js, nginx, a load balancer) reuses idle
    # connections; at uvicorn's own 5 s default the server closes one while
    # the proxy is sending on it, and the proxy answers 502/500 (ECONNRESET).
    # The server must outlast the proxy's idle timeout.
    uvicorn_kwargs.setdefault("timeout_keep_alive", keep_alive_seconds())
    uvicorn_kwargs.setdefault(
        "timeout_worker_healthcheck", worker_healthcheck_seconds()
    )

    warn_if_forwarding_trusts_everyone(
        proxy_headers, uvicorn_kwargs.get("forwarded_allow_ips")
    )

    uvicorn.run(
        "zephyrex.app:instance",
        host=host,
        port=port,
        workers=workers,
        log_level=log_level,
        proxy_headers=proxy_headers,
        reload=reload,
        factory=True,
        **uvicorn_kwargs,
    )

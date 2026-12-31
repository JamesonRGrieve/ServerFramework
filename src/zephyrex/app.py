# SPDX-License-Identifier: AGPL-3.0-or-later
import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

# Venv + dependency bootstrap lives in ``bootstrap.py`` so importing
# ``app`` for its ``instance``/``build_app`` factories does not pull in
# subprocess/venv machinery. ``setup_python_path`` is re-exported here
# for backwards compatibility — several other functions in this module
# call it by its short name.
from zephyrex.bootstrap import run_venv_bootstrap as _venv  # noqa: F401
from zephyrex.bootstrap import setup_python_path
from zephyrex.lib.Logging import logger

if __name__ == "__main__":
    _venv()

### -------------------------------------------------------------
### ------- PATH SETUP COMPLETE, IMPORT LOCAL MODULES HERE ------
### -------------------------------------------------------------

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from zephyrex.database.DatabaseManager import DatabaseManager
from zephyrex.lib.Environment import env, inflection
from zephyrex.pydantic2.registry import ModelRegistry

# The installed framework's own source tree: what the source headers and
# GET /source hash and check.
PACKAGE_ROOT = Path(__file__).resolve().parent


def redacted_validation_errors(errors: Any) -> List[Dict[str, Any]]:
    """A request's validation errors as a client may see them: each
    entry's ``type``, ``loc``, ``msg`` (and ``url``), never its ``input`` or
    ``ctx``. The input is the value submitted (a password, an API key, a
    recovery answer; for a missing field, the whole body), and ``ctx`` can
    carry it back too: a 422 body is kept by proxies, devtools and client
    error logs."""
    if not isinstance(errors, (list, tuple)):
        return []
    return [
        {key: value for key, value in entry.items() if key not in ("input", "ctx")}
        for entry in errors
        if isinstance(entry, dict)
    ]


def parse_extension_csv(csv: str) -> list[str]:
    """Split a comma-separated extensions string into a trimmed, non-empty list.

    Extension names must be valid Python identifiers (alphanumeric + underscore).
    Names containing path separators, shell metacharacters, or dots are rejected.
    """
    import re

    names = [name.strip() for name in csv.split(",") if name.strip()]
    validated = []
    for name in names:
        if re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", name):
            validated.append(name)
        else:
            logger.warning("Rejected invalid extension name: %s", name)
    return validated


def _install_extension_deps(
    extensions_str: str,
) -> tuple[list[str], list[str]]:
    """Install extension dependencies and return ``(failed, successful)`` lists."""
    from zephyrex.extensions.AbstractExtensionProvider import ExtensionRegistry

    extension_names = parse_extension_csv(extensions_str)
    if not extension_names:
        return [], []

    registry = ExtensionRegistry(extensions_str)
    install_results = registry.install_extension_dependencies(extension_names)

    failed = [
        dep_name
        for dep_name, success in install_results.items()
        if not success and not dep_name.endswith("_error")
    ]
    successful = [
        dep_name
        for dep_name, success in install_results.items()
        if success and not dep_name.endswith("_error")
    ]
    return failed, successful


def setup_extension_dependencies():
    """Install PIP dependencies for all configured extensions using ExtensionRegistry"""
    from zephyrex.lib.Environment import env
    from zephyrex.lib.Logging import logger

    setup_python_path()

    app_extensions_str = env("APP_EXTENSIONS")
    if not app_extensions_str:
        logger.debug("No extensions configured, skipping extension dependency check")
        return True

    logger.info(f"Installing dependencies for extensions: {app_extensions_str}")

    try:
        failed, _successful = _install_extension_deps(app_extensions_str)
        if failed:
            logger.error(f"Failed to install some extension dependencies: {failed}")
            return False
        logger.info("Extension dependency installation completed")
        return True

    except Exception as e:
        logger.error(f"Error installing extension dependencies: {e}")
        return False


if __name__ == "__main__":
    setup_extension_dependencies()


def install_extension_dependencies_with_restart(extensions_str: str):
    """Install extension dependencies and restart if needed.

    Opt-in via INSTALL_EXTENSION_DEPS=true. Production deployments
    should install deps at image build time instead.
    """
    from zephyrex.lib.Logging import logger

    if not extensions_str:
        return

    if os.environ.get("INSTALL_EXTENSION_DEPS", "false").lower() not in (
        "true",
        "1",
        "yes",
    ):
        return

    restart_flag = os.environ.get("_APP_DEPENDENCY_RESTART", "0")
    if restart_flag == "1":
        logger.debug(
            "Skipping dependency installation - already restarted for dependencies"
        )
        return

    logger.debug(f"Installing dependencies for extensions: {extensions_str}")

    try:
        failed, successful = _install_extension_deps(extensions_str)

        if failed:
            logger.error(f"Failed to install extension dependencies: {failed}")
            from zephyrex import ExtensionLoadError

            raise ExtensionLoadError(
                f"Failed to install extension dependencies: {failed}"
            )

        if successful:
            logger.info(f"Successfully installed extension dependencies: {successful}")
            logger.info(
                "Restarting application to ensure dependencies are properly loaded..."
            )
            os.environ["_APP_DEPENDENCY_RESTART"] = "1"
            os.execl(sys.executable, sys.executable, *sys.argv)

    except Exception as e:
        logger.error(f"Error installing extension dependencies: {e}")
        from zephyrex import ExtensionLoadError

        raise ExtensionLoadError(f"Failed to setup extension dependencies: {e}")


def create_registry_with_db_manager(db_manager, extensions_list: Optional[str] = None):
    """Create a ModelRegistry with the proper DatabaseManager attached.

    Sentinel: ``extensions_list=None`` means "fall back to APP_EXTENSIONS";
    ``extensions_list=""`` means "no extensions". The env-var lookup
    happens inside the function body so consumers that import the package
    and then set ``os.environ['APP_EXTENSIONS']`` before calling get the
    expected value (Item 65).
    """
    from zephyrex.extensions.AbstractExtensionProvider import ExtensionRegistry
    from zephyrex.lib.Logging import logger

    if extensions_list is None:
        extensions_list = env("APP_EXTENSIONS")

    logger.debug(
        f"create_registry_with_db_manager: extensions_list={extensions_list}, extensions_str={extensions_list}"
    )

    # Create ExtensionRegistry with CSV initialization (replaces deprecated scoped_import)
    extension_registry = ExtensionRegistry(extensions_list or "")

    # The registry registered each listed extension's required dependencies
    # too (``loaded_extension_names`` names them), so installs, model
    # discovery and model binding take its resolved list, in dependency
    # order: a dependency read only from the configured list was "loaded"
    # with none of its models bound. A configured name the registry couldn't
    # load is kept, so the scoped import still refuses to start without it.
    resolved = parse_extension_csv(extension_registry.csv)
    configured = parse_extension_csv(extensions_list or "")
    declined = extension_registry.declined_extensions
    extensions_list = ",".join(
        resolved
        + [name for name in configured if name not in resolved and name not in declined]
    )

    install_extension_dependencies_with_restart(extensions_list)

    # Discover extension models for backward compatibility
    if extensions_list:
        extension_names = parse_extension_csv(extensions_list)
        logger.debug(
            f"Calling discover_extension_models with extension_names={extension_names}"
        )

        extension_registry.discover_extension_models(extension_names)
        logger.debug(
            f"After discover_extension_models, extension_models count: {len(extension_registry.extension_models)}"
        )
    else:
        logger.debug("No extensions_str, skipping discovery")

    # Create ModelRegistry with ExtensionRegistry and auto-bind models
    registry = ModelRegistry(
        database_manager=db_manager,
        extension_registry=extension_registry,
        auto_bind_models=True,
        extensions_str=extensions_list,
    )

    return registry


@contextmanager
def environment_overrides(overrides: Dict[str, Any]):
    """Context manager for temporarily overriding environment variables."""
    if overrides:
        from unittest.mock import patch

        from zephyrex.lib.Environment import settings

        with patch.dict(os.environ, overrides), patch.multiple(settings, **overrides):
            yield
    else:
        yield


def prepare_overrides(db_prefix: str, extensions: Optional[str]) -> Dict[str, str]:
    """Prepare environment variable overrides based on parameters."""
    overrides = {}

    if db_prefix:
        original_db_name = env("DATABASE_NAME")
        overrides["DATABASE_NAME"] = f"{db_prefix}.{original_db_name}"

    if extensions is not None:
        overrides["APP_EXTENSIONS"] = extensions
        logger.debug(f"Setting APP_EXTENSIONS override to '{extensions}'")

    return overrides


def instance(
    db_prefix: str = "",
    extensions: Optional[str] = None,
    extensions_path: Optional[str] = None,
):
    """
    Create a FastAPI application instance with database prefix and extension configuration.

    Sentinel (Item 65): ``extensions=None`` means "fall back to
    APP_EXTENSIONS" -- the env lookup happens inside the function body so
    a consumer can ``import zephyrex`` then
    ``os.environ['APP_EXTENSIONS'] = 'payment'`` then ``run()`` and have
    the override picked up. ``extensions=""`` means unambiguously "no
    extensions" and bypasses the env fallback.

    Args:
        db_prefix: Prefix to add to the original DATABASE_NAME (e.g., "test" or "test.payment")
        extensions: Extensions to load. ``None`` -> read APP_EXTENSIONS.
            ``""`` -> load none. CSV string -> load those.
        extensions_path: Filesystem path to discover extensions from.
            Consumer extensions live here; bundled extensions are still found
            automatically. ``None`` -> read EXTENSIONS_PATH env var or use bundled.

    Returns:
        Configured FastAPI application instance with isolated ModelRegistry
    """
    if extensions_path is not None:
        from zephyrex.lib.Paths import set_extensions_root

        set_extensions_root(extensions_path)
    elif os.environ.get("EXTENSIONS_PATH"):
        from zephyrex.lib.Paths import set_extensions_root

        set_extensions_root(os.environ["EXTENSIONS_PATH"])

    if extensions is None:
        extensions = env("APP_EXTENSIONS")

    logger.debug(
        f"instance() called with db_prefix='{db_prefix}', extensions='{extensions}'"
    )
    logger.info(
        f"Booting {env('APP_NAME')}, please report any issues to {env('APP_REPOSITORY')}"
    )

    with environment_overrides(prepare_overrides(db_prefix, extensions)):
        db_manager = DatabaseManager(db_prefix)
        instance_model_registry = None
        try:
            instance_model_registry = create_registry_with_db_manager(
                db_manager, extensions
            )
            try:
                instance_model_registry.commit()
            except Exception as e:
                logger.error(f"Error booting {env('APP_NAME')} instance: {e}")
                from zephyrex import StartupError

                raise StartupError(
                    f"Error booting {env('APP_NAME')} instance: {e}"
                ) from e
            return build_app(instance_model_registry)
        except BaseException:
            # A refused boot (StartupError, the CORS gate, anything build_app
            # raises) would otherwise keep its engines, pooled connections and
            # SQLite files open for the life of the process.
            _dispose_failed_boot(db_manager, instance_model_registry)
            raise


def _dispose_failed_boot(
    db_manager: DatabaseManager, registry: Optional[ModelRegistry] = None
) -> None:
    """Release what a boot that raised opened; never mask its exception."""
    try:
        if registry is not None:
            # Its GraphQL manager stayed in the process-wide contribution
            # registry, and kept all the refused boot had built.
            registry.unbind_app()
        db_manager.cleanup_thread()
        db_manager.dispose_all()
        release_app_caches()
    except Exception as cleanup_error:  # the boot's own exception wins
        logger.error(f"Disposing a failed boot's database failed: {cleanup_error}")


# FastAPI (0.142) classifies every dependency callable through lru_caches
# keyed by the callable (4096 entries each). Ours are per-app closures over
# the app's ModelRegistry, so a disposed app stayed reachable from them, with
# everything it built (20-30 MB), until 4096 newer callables pushed it out
# (sf-tests-23f). Private API: each name is looked up, never required.
_FASTAPI_CALLABLE_CACHES = (
    "_is_gen_callable_cached",
    "_is_async_gen_callable_cached",
    "_is_coroutine_callable_cached",
)


def release_app_caches() -> None:
    """Drop what process-wide caches keep of disposed apps. Called when an
    app is disposed in a process that goes on (a failed boot, a test app);
    a live app only recomputes what it next asks for."""
    try:
        from fastapi.dependencies import models as fastapi_models
    except ImportError:  # pragma: no cover - fastapi is a dependency
        return
    for name in _FASTAPI_CALLABLE_CACHES:
        cache_clear = getattr(getattr(fastapi_models, name, None), "cache_clear", None)
        if cache_clear is not None:
            cache_clear()


# Sentinel exit code used by the SIGHUP handler so the supervisor can tell
# "operator asked us to restart" apart from "we crashed". 75 == EX_TEMPFAIL.
SIGHUP_RESTART_EXIT_CODE = 75


def install_sighup_handler(app: FastAPI) -> None:
    """Register a SIGHUP handler that performs a clean graceful restart.

    Item 20 refinement: in-process rebind of FastAPI routers, hooks, and
    background services is intentionally out of scope -- it requires
    rewriting Pydantic/SQLAlchemy/Strawberry registration paths to
    survive class-identity changes. Instead we perform the diff
    computation in-process (so the operator's logs document what
    changed) and then exit with ``SIGHUP_RESTART_EXIT_CODE`` so the
    supervisor (systemd ``Restart=on-failure``, k8s ``restartPolicy:
    Always``, ``docker --restart=always``) respawns us with the new
    extension state.

    This handler is a no-op on platforms that do not have ``SIGHUP``
    (e.g. Windows) and inside pytest runs (the env-var check below).
    """
    import signal
    import weakref

    if not hasattr(signal, "SIGHUP"):
        # Windows etc. -- no SIGHUP. Operators on those platforms run a
        # blue-green deployment instead.
        return

    # The handlers hold the app weakly: the signal table is process-wide
    # and outlives the app, and gc cannot see into it, so a handler closed
    # over the app kept every app ever built alive (sf-tests-24f).
    app_ref = weakref.ref(app)

    def _handle_sighup(signum, frame):  # pragma: no cover -- signal path
        from zephyrex.extensions.HotReload import rebuild_registry
        from zephyrex.lib.Logging import logger

        app = app_ref()
        if app is None:
            return
        logger.info(
            "SIGHUP received -- draining, then computing extension registry diff"
        )
        app.state.draining = True
        try:
            registry = getattr(app.state, "model_registry", None)
            ext_registry = (
                getattr(registry, "extension_registry", None) if registry else None
            )
            if ext_registry is None:
                logger.warning(
                    "SIGHUP: no extension registry on app.state; exiting anyway"
                )
            else:
                _, diff = rebuild_registry(ext_registry, run_migrations=True)
                logger.info(f"SIGHUP: {diff.summary()}")
        except Exception as e:
            logger.error(f"SIGHUP diff/migration failed: {e}", exc_info=True)

        # Suppress the actual exit when running under pytest so test
        # assertions can verify handler installation without aborting
        # the test runner.
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return

        logger.info(
            f"SIGHUP graceful restart: exiting with code {SIGHUP_RESTART_EXIT_CODE} "
            f"so the supervisor respawns with new extension state"
        )
        # Use os._exit so we drop in-flight requests rather than risking a
        # deadlock during shutdown. The supervisor restarts us immediately
        # so dropped requests cost a single retry, not a multi-second
        # graceful shutdown. Operators that need bounded request drain run
        # blue-green at the LB level instead.
        os._exit(SIGHUP_RESTART_EXIT_CODE)

    # Under ``zephyrex.run`` uvicorn builds the app inside ``serve``, after it
    # installed its own SIGTERM handler; replacing that handler left SIGTERM
    # only marking the app draining, so the server never shut down. Ours
    # marks it draining and hands the signal on to the handler it replaced
    # (uvicorn's graceful shutdown), or to the default action if none.
    # A handler of an earlier app that is gone is skipped, so building app
    # after app in one process does not grow a chain of handlers.
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    while True:
        earlier_app = getattr(previous_sigterm, "_zephyrex_app", None)
        if earlier_app is None or earlier_app() is not None:
            break
        previous_sigterm = getattr(previous_sigterm, "_zephyrex_previous")

    def _handle_sigterm(signum, frame):
        from zephyrex.lib.Logging import logger

        app = app_ref()
        if app is not None:
            logger.info("SIGTERM received -- draining")
            app.state.draining = True
        if callable(previous_sigterm):
            previous_sigterm(signum, frame)
        elif previous_sigterm != signal.SIG_IGN:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)

    setattr(_handle_sigterm, "_zephyrex_app", app_ref)
    setattr(_handle_sigterm, "_zephyrex_previous", previous_sigterm)
    try:
        signal.signal(signal.SIGHUP, _handle_sighup)
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (ValueError, OSError) as e:
        # ``signal.signal`` only works on the main thread. Workers in some
        # uvicorn configurations call ``build_app`` off-main; in that
        # case we silently skip -- the master process owns the signal.
        logger.debug(f"Could not install SIGHUP handler: {e}")


def _start_background_services(app) -> list:
    """Start opt-in background services for this worker.

    Generic and extension-agnostic: every loaded extension that defines a
    ``register_services(model_registry, requester_id)`` classmethod is asked for
    its :class:`AbstractService` instances; each is registered in the
    ``ServiceRegistry``, started, and given an ``asyncio`` task running its
    service loop. Returns the created tasks so the caller can cancel them on
    shutdown. Services run as a system driver (ROOT) identity.
    """
    import asyncio

    from zephyrex.lib.Environment import env
    from zephyrex.lib.Logging import logger
    from zephyrex.logic.AbstractService import ServiceRegistry

    model_registry = getattr(app.state, "model_registry", None)
    if model_registry is None:
        return []
    extension_registry = getattr(model_registry, "extension_registry", None)
    if extension_registry is None:
        return []

    requester_id = env("ROOT_ID")
    tasks: list = []
    for extension_class in getattr(extension_registry, "extensions", []) or []:
        register = getattr(extension_class, "register_services", None)
        if not callable(register):
            continue
        try:
            services = register(
                model_registry=model_registry, requester_id=requester_id
            )
        except Exception as exc:
            logger.error(
                f"Extension "
                f"{getattr(extension_class, 'name', extension_class)} "
                f"register_services failed: {exc}"
            )
            continue
        for service in services or []:
            ServiceRegistry.register(service.service_id, service)
            service.start()
            tasks.append(asyncio.create_task(service.run_service_loop()))
            logger.info(
                f"Started background service {service.__class__.__name__} "
                f"({service.service_id})"
            )
    return tasks


def _bus_installed_by_startup(bus_before_startup: Any) -> Any:
    """The event bus this app's startup installed (Valkey's), or None."""
    from zephyrex.logic.EventBus import get_event_bus

    active = get_event_bus()
    return None if active is bus_before_startup else active


def _home_event_bus_here() -> None:
    """Record this worker's loop as the active event bus's home, once startup
    has installed the bus it will use (Valkey's, when configured).

    A publish from a thread (a sync route, a manager hook run off the loop)
    goes to the bus's home loop, the one its transport belongs to. Without
    this, the home was only learned from a publish or subscribe on the loop,
    and a worker whose routes all run off the loop never made one: its
    publishes fell back to a short-lived loop the transport refused, and the
    events were lost (rpg-ai dev, 2026-12-14: 278 room events in an hour)."""
    from zephyrex.logic.EventBus import get_event_bus

    get_event_bus().note_home_loop()


async def _close_started_event_bus(installed: Any) -> None:
    """Close the event bus this app's startup installed, whether or not it is
    still the active one. If it is, a fresh in-memory bus takes its place
    first, so its followers (and a later app in this process) have an open
    bus. A bus another app installed is that app's to close; the process's
    default in-memory bus holds nothing to release."""
    from zephyrex.logic.EventBus import (
        InMemoryEventBus,
        get_event_bus,
        set_event_bus,
    )

    if installed is None:
        return
    if get_event_bus() is installed:
        set_event_bus(InMemoryEventBus())
    try:
        await installed.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Event bus close at shutdown failed: %s", exc)


def credentials_hash(credential: str) -> str:
    """A fingerprint of a request's credential (its bearer token or API key)
    that tells requesters apart without carrying the credential: empty for
    none."""
    if not credential:
        return ""
    import hashlib

    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def _include_extension_routers(app: FastAPI, model_registry: Any) -> None:
    """Mount what each loaded extension's ``routers()`` hook returns. An
    extension that is not loaded is never asked, so it serves nothing."""
    from zephyrex import RouterRegistrationError

    extension_registry = getattr(model_registry, "extension_registry", None)
    for extension_class in getattr(extension_registry, "extensions", None) or []:
        name = getattr(extension_class, "name", extension_class)
        try:
            for router in extension_class.routers(model_registry=model_registry):
                app.include_router(router)
        except Exception as e:
            logger.error(f"CRITICAL: Failed to include routers of {name}: {e}")
            raise RouterRegistrationError(
                f"Critical error loading routers of extension {name}: {e}"
            ) from e


def build_app(model_registry: ModelRegistry):
    """
    FastAPI application factory function with ModelRegistry.
    Returns a configured FastAPI application instance.

    Args:
        model_registry: ModelRegistry instance with bound models
    """
    from zephyrex.lib.Environment import env
    from zephyrex.lib.Logging import logger

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Handles startup and shutdown events for each worker"""
        db_mgr = getattr(app.state, "DB", None)
        if db_mgr is None:
            import os

            db_prefix = (
                "test.lifespan_fallback"
                if os.environ.get("PYTEST_CURRENT_TEST")
                else ""
            )
            db_mgr = DatabaseManager(db_prefix)
            db_mgr.init_engine_config()
        db_mgr.init_worker()
        from zephyrex.logic.BackgroundWork import reopen

        reopen(db_mgr)  # a lifespan run again takes background work again

        from zephyrex.lib.LoopWatchdog import start_loop_watchdog

        watchdog = start_loop_watchdog()

        # Hash the shipped source for the source headers now, on a thread,
        # rather than on the first request.
        import asyncio

        from zephyrex.lib.Provenance import compute_source_state

        asyncio.get_running_loop().run_in_executor(
            None, compute_source_state, PACKAGE_ROOT
        )

        from zephyrex.logic.EventBus import get_event_bus

        # The bus before startup: if startup swaps in another (Valkey's),
        # shutdown closes that one, which this app owns.
        bus_before_startup = get_event_bus()
        valkey_client = None
        valkey_uri = getattr(app.state, "_valkey_uri", None)
        if valkey_uri:
            try:
                from zephyrex.extensions.database_memory.PRV_Valkey import (
                    PRV_Valkey,
                    ValkeyConnectionStub,
                )

                _stub = ValkeyConnectionStub(api_key=valkey_uri)
                valkey_client = PRV_Valkey.connect(_stub)
                await valkey_client.ping()
                app.state.valkey = valkey_client
                _redacted = (
                    valkey_uri.split("@")[-1] if "@" in valkey_uri else valkey_uri
                )
                logger.info("Valkey connected: %s", _redacted)

                from zephyrex.extensions.database_memory.EXT_DatabaseMemory import (
                    EXT_DatabaseMemory,
                )

                EXT_DatabaseMemory.wire_framework_backends(valkey_client)
            except ImportError:
                logger.warning(
                    "VALKEY_URI is set but 'redis' package is not installed. "
                    "Install with: pip install zephyrex[cache]. "
                    "Falling back to in-memory backends."
                )
                valkey_client = None
            except Exception as exc:
                logger.warning(
                    "Valkey connection failed (%s); falling back to in-memory backends",
                    exc,
                )
                valkey_client = None

        if valkey_client is None:
            workers = int(os.environ.get("UVICORN_WORKERS", "1"))
            if workers > 1:
                logger.warning(
                    "UVICORN_WORKERS=%d but VALKEY_URI is not set — "
                    "rate limiter, event bus, advisory locks, and replay cache "
                    "are per-process in-memory singletons. Set VALKEY_URI to "
                    "enable distributed backends.",
                    workers,
                )

        # Extension lifecycle: each loaded extension starts once the worker's
        # database engine (and Valkey, when configured) is ready, and stops
        # before they close.
        # The operator's provider instances, as extensions that trust only the
        # operator's will judge them: say which operator-scoped ones are not.
        try:
            from zephyrex.logic.BLL_Providers import warn_non_operator_instances

            warn_non_operator_instances(model_registry)
        except Exception as exc:  # a check, never a reason not to start
            logger.warning(f"Could not check the operator's provider instances: {exc}")

        extension_registry = model_registry.extension_registry
        if extension_registry is not None:
            extension_registry.start_extensions()
        installed_bus = _bus_installed_by_startup(bus_before_startup)
        _home_event_bus_here()

        # Opt-in background services (Item: agent invocation monitor et al.).
        # Off by default so existing deployments are unaffected; when
        # RUN_BACKGROUND_SERVICES=true, each loaded extension that defines
        # ``register_services(model_registry, requester_id)`` gets its services
        # registered and their loops started for this worker.
        background_tasks: list = []
        if (env("RUN_BACKGROUND_SERVICES") or "").strip().lower() == "true":
            try:
                background_tasks = _start_background_services(app)
            except Exception as exc:  # never let a service break worker startup
                logger.error(f"Failed to start background services: {exc}")

        # GraphQL subscription events: Valkey when configured and answering,
        # else in-process (never raises). Started last, so nothing after it
        # can fail before the ``finally`` that stops it.
        from zephyrex.pydantic2.strawberry.bus import (
            start_subscription_bus,
            stop_subscription_bus,
        )

        subscription_bus = await start_subscription_bus()

        try:
            yield
        finally:
            import asyncio

            from zephyrex.logic.BackgroundWork import drain

            # In-flight background work (non-blocking hooks, mail, agent
            # wake-ups) finishes, within a bound, while the providers and the
            # database it needs are still up; then nothing new starts.
            await asyncio.to_thread(drain, db_mgr)
            await asyncio.to_thread(drain, None, close=False)
            for task in background_tasks:
                task.cancel()
            try:
                await stop_subscription_bus(subscription_bus)
            except Exception as exc:
                logger.warning("Stopping the GraphQL subscription bus: %s", exc)
            if extension_registry is not None:
                extension_registry.stop_extensions()
            await _close_started_event_bus(installed_bus)
            if valkey_client is not None:
                try:
                    from zephyrex.extensions.database_memory.PRV_Valkey import (
                        PRV_Valkey,
                        ValkeyConnectionStub,
                    )

                    _stub = ValkeyConnectionStub(api_key=valkey_uri)
                    await PRV_Valkey.close(_stub)
                except Exception as exc:
                    logger.debug("Valkey close error: %s", exc)
            await db_mgr.close_worker()
            if watchdog is not None:
                watchdog.stop()
            # A process that goes on after this app's lifespan (an embedding
            # host, a test client) must not keep it through FastAPI's caches.
            try:
                release_app_caches()
            except Exception as exc:  # never fail a shutdown over a cache
                logger.warning("Releasing the app's cached callables failed: %s", exc)

    # H-4 — gate the OpenAPI surface in production and staging (a staging
    # deployment is reachable and holds production's secrets). Unauthenticated
    # docs let an attacker enumerate every route, parameter, and admin
    # endpoint without any rate-limited probe. Set EXPOSE_DOCS=true if a
    # deployment genuinely wants public docs.
    from zephyrex.lib.Environment import is_production_like

    production_like = is_production_like()
    expose_docs = (env("EXPOSE_DOCS") or "").strip().lower() == "true"
    docs_enabled = expose_docs or not production_like

    app = FastAPI(
        title=env("APP_NAME"),
        version=env("APP_VERSION"),
        description=f"{env('APP_NAME')} is {inflection.a(env('APP_DESCRIPTION'))}. Source, issues and more information: {env('APP_REPOSITORY')}",
        openapi_url="/openapi.json" if docs_enabled else None,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        lifespan=lifespan,
    )
    # FastAPI 0.16x takes the OpenAPI version as an attribute only (the
    # keyword raised TypeError); pinned so a moved default can't change it.
    app.openapi_version = "3.1.0"
    app.extensions = {}  # type: ignore[attr-defined]

    # ------------------------------------------------------------------
    # CORS configuration (Item 71a).
    #
    # Production and staging deployments MUST declare allowed origins via
    # the ``APP_CORS_ALLOWED_ORIGINS`` env var (comma-separated). The
    # framework refuses to start if either is configured with a wildcard
    # origin or with ``allow_credentials=True`` + ``*``. Development
    # deployments without an explicit allowlist fall back to ``*``
    # (without credentials) and emit a startup warning.
    # ------------------------------------------------------------------
    from zephyrex.lib.InboundSecurity import parse_cors_origins, validate_cors_config
    from zephyrex.lib.SessionCookies import SessionCookieMiddleware

    app_env = "production" if production_like else "development"
    raw_origins = env("APP_CORS_ALLOWED_ORIGINS", default="")
    parsed_origins = parse_cors_origins(raw_origins)

    if not parsed_origins:
        # No explicit allowlist. Production refuses to start; dev warns + uses *.
        if app_env == "production":
            validate_cors_config(
                allow_origins=["*"],
                allow_credentials=True,
                app_env="production",
            )
            # Unreachable — validate_cors_config raises in this branch.
            raise RuntimeError(
                "CORS misconfiguration: APP_ENV=production with no "
                "APP_CORS_ALLOWED_ORIGINS allowlist."
            )
        logger.warning(
            "APP_CORS_ALLOWED_ORIGINS is empty; falling back to '*' without "
            "credentials. Set APP_CORS_ALLOWED_ORIGINS for non-development "
            "deployments."
        )
        cors_origins = ["*"]
        cors_credentials = False
    else:
        # Validate explicit allowlist; production with '*' fails fast.
        cors_origins = parsed_origins
        cors_credentials = "*" not in parsed_origins
        validate_cors_config(
            allow_origins=cors_origins,
            allow_credentials=cors_credentials,
            app_env=app_env,
        )

    # Item 71b — inbound rate-limit enforcement.
    #
    # The middleware is mounted unconditionally; it is a no-op for routes
    # that have not been stamped with @rate_limit. Route discovery runs
    # below after every router has been mounted onto the app.
    from zephyrex.lib.InboundSecurity import (
        BodySizeLimitMiddleware,
        ETagMiddleware,
        JSONDepthMiddleware,
        PathSanitizationMiddleware,
        ProxyHeaderSanitizationMiddleware,
        RateLimitMiddleware,
        RequestSmugglingMiddleware,
        SecurityHeadersMiddleware,
    )

    class DrainingMiddleware:
        """Returns 503 when the app is draining (SIGHUP graceful shutdown)."""

        def __init__(self, asgi_app):
            self.app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "http" and getattr(app.state, "draining", False):
                body = json.dumps(
                    {"detail": "Service unavailable — shutting down"}
                ).encode()
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"retry-after", b"5"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
            await self.app(scope, receive, send)

    # ------------------------------------------------------------------
    # The middleware stack. Starlette runs the last one added outermost, so
    # they are added innermost first; the request meets them bottom-up:
    #
    #   WorkerBalance                         a busy worker lets go of the
    #                                         connection after the response
    #   SecurityHeaders, SourceHeaders, CORS  every response carries them,
    #                                         the refusals below included
    #   Draining                              503 while shutting down
    #   RequestSmuggling, ProxyHeader-        refuse or clean the request
    #   Sanitization, PathSanitization        before anything reads it
    #   BodySizeLimit                         413 past the body cap
    #   RequestSessionScope                   closes the sessions it opened
    #   SessionCookie                         cookie -> bearer, CSRF
    #   RequestContext                        the request's auth memo, and
    #                                         RequestContext.user from the
    #                                         bearer or the cookie's token
    #   RateLimit                             counts per ip, user or tenant
    #   ContentNegotiation                    transcodes only a body that
    #                                         passed the cap and the limit
    #   JSONDepth                             the JSON the route will parse
    #   ETag                                  validators on the JSON answer
    # ------------------------------------------------------------------

    from zephyrex.database.RequestSessions import RequestSessionScope
    from zephyrex.database.StaticPermissions import TeamReachMiddleware
    from zephyrex.lib.QueryBudget import QueryBudgetMiddleware
    from zephyrex.lib.ContentNegotiation import ContentNegotiationMiddleware
    from zephyrex.lib.Provenance import SourceHeadersMiddleware
    from zephyrex.lib.RequestContextMiddleware import RequestContextMiddleware

    app.add_middleware(ETagMiddleware)
    app.add_middleware(JSONDepthMiddleware)
    app.add_middleware(ContentNegotiationMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(SessionCookieMiddleware)
    # One query budget per request (zephyrex.lib.QueryBudget).
    app.add_middleware(QueryBudgetMiddleware)
    # Each requester's team reach resolved once per request
    # (zephyrex.database.StaticPermissions.team_reach_scope).
    app.add_middleware(TeamReachMiddleware)
    app.add_middleware(RequestSessionScope)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(PathSanitizationMiddleware)
    app.add_middleware(ProxyHeaderSanitizationMiddleware)
    app.add_middleware(RequestSmugglingMiddleware)
    app.add_middleware(DrainingMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=cors_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Where this source is offered and whether it is what was published
    # (AGPL-3.0 section 13); always on.
    app.add_middleware(
        SourceHeadersMiddleware,
        root=PACKAGE_ROOT,
        link=lambda: env("APP_REPOSITORY"),
    )
    # H-4: strict response headers (CSP, nosniff, frame-deny, HSTS in
    # production) on every response.
    app.add_middleware(SecurityHeadersMiddleware)
    # A busy worker closes kept-alive connections after their response, so
    # the proxy's next request reaches a worker with room
    # (zephyrex.lib.WorkerBalance); outermost, so every response counts.
    from zephyrex.lib.WorkerBalance import WorkerBalanceMiddleware

    app.add_middleware(WorkerBalanceMiddleware)

    # Add middleware to catch JSON parsing errors early
    from starlette.requests import Request as StarletteRequest

    from zephyrex.pydantic2.fastapi import _error_envelope

    @app.exception_handler(json.JSONDecodeError)
    async def json_decode_error_handler(request: Request, exc: json.JSONDecodeError):
        return JSONResponse(
            status_code=400,
            content={
                "detail": _error_envelope(
                    "Invalid JSON syntax in request body", code="json_parse_error"
                )
            },
        )

    from zephyrex.lib.AdvisoryLock import LockTimeoutError

    @app.exception_handler(LockTimeoutError)
    async def lock_timeout_handler(request: Request, exc: LockTimeoutError):
        return JSONResponse(
            status_code=423,
            content={"detail": _error_envelope("Resource is locked", code="locked")},
            headers={"Retry-After": "5"},
        )

    try:
        from zephyrex.extensions.quota.BLL_Quota import QuotaExhaustedError

        @app.exception_handler(QuotaExhaustedError)
        async def quota_exhausted_handler(request: Request, exc: QuotaExhaustedError):
            return JSONResponse(
                status_code=507,
                content={
                    "detail": _error_envelope(
                        "Quota exceeded",
                        code="quota_exceeded",
                        scope=exc.scope,
                        ability=exc.ability,
                        period=exc.period,
                    )
                },
            )

    except ImportError:
        pass

    def make_json_serializable(obj):
        """Recursively convert objects to JSON-serializable format.

        M-6 — secret types (Pydantic ``SecretStr``, framework ``SecretValue``,
        ``CredentialRef``) are explicitly redacted to ``"***"`` BEFORE the
        ``model_dump`` / ``str()`` fallback. Without this, a credential
        carried in an exception detail (or a model returned by a route that
        forgot to scrub it) reaches the client in cleartext.
        """
        # Hard-redact known secret carriers first.
        try:
            from pydantic import SecretBytes, SecretStr

            if isinstance(obj, (SecretStr, SecretBytes)):
                return "***"
        except ImportError:
            pass
        try:
            from zephyrex.lib.Credentials import (
                CredentialRef,
                SecretValue,
            )

            if isinstance(obj, (SecretValue, CredentialRef)):
                return "***"
        except ImportError:
            pass

        if isinstance(obj, (str, int, float, bool, type(None))):
            return obj
        elif hasattr(obj, "model_dump"):
            # Pydantic model
            try:
                return obj.model_dump(mode="json")
            except Exception:
                logger.warning(
                    "make_json_serializable: model_dump failed; "
                    "falling back to str()",
                    exc_info=True,
                )
                return str(obj)
        elif isinstance(obj, dict):
            # Recursively handle dicts
            return {k: make_json_serializable(v) for k, v in obj.items()}
        elif isinstance(obj, (list, tuple, set)):
            # Recursively handle iterables
            return [make_json_serializable(item) for item in obj]
        elif hasattr(obj, "__dict__"):
            # Other objects with __dict__
            try:
                # Try to get a dict representation
                if hasattr(obj, "to_dict"):
                    return obj.to_dict()
                elif hasattr(obj, "dict"):
                    return obj.dict()
                else:
                    # Last resort - convert to string
                    return str(obj)
            except Exception:
                logger.warning(
                    "make_json_serializable: dict-style coercion failed; "
                    "falling back to str()",
                    exc_info=True,
                )
                return str(obj)
        else:
            # Fallback to string representation
            return str(obj)

    from zephyrex.lib.Preconditions import PreconditionError

    # 412/428: the precondition contract's own body, ``{detail, current}``
    # (a batch adds ``stale_ids``) and ``{detail: "If-Match required"}``.
    @app.exception_handler(PreconditionError)
    async def precondition_handler(request: Request, exc: PreconditionError):
        return JSONResponse(
            status_code=exc.status_code, content=exc.body(), headers=exc.headers
        )

    # Add exception handler for HTTPException to ensure JSON serializable details
    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        # Ensure the detail is JSON serializable
        detail = make_json_serializable(exc.detail)

        return JSONResponse(
            status_code=exc.status_code, content={"detail": detail}, headers=exc.headers
        )

    # Item 85 — generic uncaught-exception handler. Routes the exception
    # to the configured ``ErrorReporter`` (Sentry, Rollbar, or no-op)
    # after logging, so production deployments get a single integration
    # point for error aggregation. The handler always returns a generic
    # 500 — handlers above (HTTPException, RequestValidationError,
    # JSONDecodeError) own the structured-error responses for the
    # framework's typed failure modes.
    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        from zephyrex.lib.Logging import get_error_reporter
        from zephyrex.pydantic2.fastapi.resource import integrity_response

        # A write the database refused for the caller's data (a unique clash,
        # a missing foreign row, a NULL required column), as on the generated routes.
        refused = integrity_response(exc)
        if refused is not None:
            logger.info(
                f"Integrity refusal in {request.method} {request.url.path}: "
                f"{type(exc).__name__}"
            )
            return JSONResponse(
                status_code=refused.status_code,
                content={"detail": refused.detail},
            )

        logger.error(
            f"Unhandled exception in {request.method} {request.url.path}: {exc}",
            exc_info=True,
        )
        try:
            get_error_reporter().report(
                exc,
                {"path": request.url.path, "method": request.method},
            )
        except Exception as reporter_error:
            logger.warning(
                "ErrorReporter.report raised; swallowing to avoid masking "
                f"the original exception. ({reporter_error})"
            )
        return JSONResponse(
            status_code=500,
            content={
                "detail": _error_envelope(
                    "Internal Server Error", code="internal_error"
                )
            },
        )

    # Add exception handler for request validation errors that might include JSON parsing issues
    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ):
        # Get the actual error details from the exception
        if hasattr(exc, "errors"):
            error_list = exc.errors()
        else:
            # For regular validation errors, return 422
            return JSONResponse(
                status_code=422,
                content={
                    "detail": _error_envelope(
                        "Validation error", code="validation_error"
                    )
                },
            )

        # Check if any of the errors are specifically JSON parsing errors
        # Look at the actual error type and location from Pydantic
        for error in error_list:
            error_type = error.get("type", "")
            error_msg = error.get("msg", "")
            error_loc = error.get("loc", [])

            # Check for actual JSON parsing error types from Pydantic
            # These occur when the JSON itself is malformed, not when field validation fails
            json_parsing_error_types = [
                "json_invalid",
                "json_type",
                "json_decode",
                "value_error.jsondecode",
            ]

            # Check for JSON parsing error messages from the JSON parser
            # Be specific to avoid catching Pydantic validation errors like "Input should be..."
            json_parsing_error_messages = [
                "JSON decode error",
                "Invalid JSON",
                "Expecting property name enclosed in double quotes",
                "Expecting value:",  # More specific - actual JSON parser message includes colon
                "Invalid control character",
                "Unterminated string",
                "Extra data:",  # More specific - actual JSON parser message includes colon
                "Expecting ',' delimiter",
                "Expecting ':' delimiter",
                "Invalid \\escape",
                "JSONDecodeError",
            ]

            # Also check if the error location suggests JSON parsing (root level, no field path)
            # JSON parsing errors typically have empty or very short location paths
            # Note: "body" is NOT a JSON parse location - it's a Pydantic validation location
            is_json_parse_location = len(error_loc) == 0 or (
                len(error_loc) == 1 and error_loc[0] == "__root__"
            )

            # If we find a JSON parsing error, return 400
            if error_type in json_parsing_error_types or (
                any(json_msg in error_msg for json_msg in json_parsing_error_messages)
                and is_json_parse_location
            ):
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid JSON syntax in request body"},
                )

        # For regular validation errors (field validation, type validation, etc.), return 422
        # These include errors like: string_type, int_type, missing, etc.
        # Use make_json_serializable to handle any non-serializable objects in error context
        # Never the submitted values (redacted_validation_errors).
        return JSONResponse(
            status_code=422,
            content={
                "detail": make_json_serializable(
                    redacted_validation_errors(exc.errors())
                )
            },
        )

    if env("REST").strip().lower() == "true":
        # Build routers using the model registry

        for manager_name, router in model_registry.ep_routers.items():
            try:
                app.include_router(router)
            except Exception as e:
                logger.error(f"CRITICAL: Failed to include router {manager_name}: {e}")
                from zephyrex import RouterRegistrationError

                raise RouterRegistrationError(
                    f"Critical error loading router for {manager_name}: {e}"
                ) from e

        _include_extension_routers(app, model_registry)

        @app.get("/health", tags=["Health"])
        async def health():
            return {"status": "UP"}

        @app.get("/source", tags=["Meta"])
        def source() -> Dict[str, Any]:
            """Where to get this server's source (AGPL-3.0 section 13), and
            whether the running source is what was published, for the
            framework and each loaded extension. A deployment running
            modified code sets APP_REPOSITORY to its own source."""
            from zephyrex import get_framework_version
            from zephyrex.lib.SourceOffer import source_offer

            registry = model_registry.extension_registry
            return source_offer(
                PACKAGE_ROOT,
                env("APP_REPOSITORY"),
                get_framework_version(),
                registry.extensions if registry is not None else (),
            )

        from zephyrex.endpoints.Operations import create_operations_router

        def _db_health_check() -> bool:
            try:
                from sqlalchemy import text

                with model_registry.DB.manager._get_db_session() as session:
                    session.execute(text("SELECT 1"))
                return True
            except Exception:
                return False

        ops_router = create_operations_router(db_check=_db_health_check)
        app.include_router(ops_router)

        # Dev-only Mermaid ERD of every entity (issue #224). Gated exactly like
        # /openapi.json — absent in production unless EXPOSE_DOCS=true — so it
        # never exposes the schema surface on a live deployment. The builder
        # lives in the metadata extension; the route reads the committed model
        # registry metadata (tables, columns, FKs, comments).
        if docs_enabled:
            from fastapi.responses import PlainTextResponse

            @app.get("/erd", tags=["Meta"], response_class=PlainTextResponse)
            async def entity_erd() -> str:
                from zephyrex.extensions.metadata.MermaidERD import (
                    build_mermaid_erd,
                )

                erd: str = build_mermaid_erd(model_registry)
                return erd

        # Prometheus scrape endpoint (#210). Served whenever the active metrics
        # backend exposes an exposition — the observability extension's
        # PrometheusMetricsBackend does when METRICS_BACKEND=prometheus; a 404
        # otherwise. Not docs-gated: scrapers need it on every deployment.
        @app.get("/metrics", tags=["Meta"])
        async def prometheus_metrics():
            from fastapi import HTTPException, Response

            from zephyrex.extensions.observability.EXT_Observability import (
                render_metrics_exposition,
            )

            # The pools' gauges as they are now, not as the last checkout left
            # them.
            pool_monitor = model_registry.DB.manager.pool_monitor
            if pool_monitor is not None:
                pool_monitor.refresh()
            exposition = render_metrics_exposition()
            if exposition is None:
                raise HTTPException(
                    status_code=404, detail="No Prometheus metrics backend is active."
                )
            payload, content_type = exposition
            return Response(content=payload, media_type=content_type)

        @app.get("/v1", tags=["Authentication"], status_code=204)
        async def verify_jwt(request: Request):
            """Verify JWT token and return 204 if valid, 401 if invalid"""
            from fastapi import HTTPException, Response

            from zephyrex.logic.BLL_Auth import UserManager

            # Get authorization header
            authorization = request.headers.get("authorization")
            if not authorization:
                raise HTTPException(status_code=401, detail="Missing or empty JWT")

            # Check for empty Bearer token (e.g., "Bearer " with no token)
            if authorization.strip() == "Bearer" or authorization.strip() == "Bearer ":
                raise HTTPException(status_code=401, detail="Missing or empty JWT")

            try:
                # Verify the JWT token
                # Pass the model_registry into UserManager.auth (auth expects model_registry as first arg)
                model_registry = getattr(request.app.state, "model_registry", None)
                user = UserManager.auth(
                    model_registry=model_registry,
                    authorization=authorization,
                    request=request,
                )

                if not user:
                    raise HTTPException(status_code=401, detail="Invalid token")

                # Return 204 No Content for successful verification
                return Response(status_code=204)

            except HTTPException:
                raise
            except Exception as e:
                logger.error(f"JWT verification error: {e}")
                raise HTTPException(status_code=401, detail="Invalid token")

    # Set up GraphQL using the model registry
    if env("GQL").strip().lower() == "true":
        if model_registry.gql:
            from starlette.requests import HTTPConnection
            from starlette.requests import Request as StarletteRequest
            from strawberry.fastapi import GraphQLRouter
            from strawberry.subscriptions import GRAPHQL_TRANSPORT_WS_PROTOCOL

            def get_context(request: HTTPConnection):
                """Context getter for GraphQL that provides authentication context.

                ``HTTPConnection``, not ``Request``: FastAPI injects it for the
                websocket (subscriptions) as well as HTTP. Typed ``Request``,
                every websocket connection failed resolving the getter.
                """
                from zephyrex.lib.Logging import logger

                context: Dict[str, str] = {}

                logger.debug(
                    f"GraphQL context getter called - Headers: {dict(request.headers)}"
                )

                # Extract requester_id from headers for GraphQL authentication
                auth_header = request.headers.get("authorization")
                api_key = request.headers.get("x-api-key")

                logger.debug(
                    f"GraphQL context: auth_header={bool(auth_header)}, api_key={bool(api_key)}"
                )

                # Check for API key first (for system entities). Constant-
                # time comparison via the canonical resolver (H-3, H-6) so
                # REST / GraphQL / factory agree on the principal.
                if api_key:
                    from zephyrex.lib.InboundSecurity import (
                        resolve_principal_from_api_key,
                    )

                    principal = resolve_principal_from_api_key(api_key)
                    if principal:
                        context["requester_id"] = principal
                        logger.debug(
                            f"GraphQL context: Authenticated via API key, principal={principal}"
                        )
                        return context

                # Fall back to JWT authentication
                elif auth_header:
                    try:
                        from zephyrex.logic.BLL_Auth import UserManager

                        # Get model_registry from app state and try JWT auth
                        model_registry = getattr(
                            request.app.state, "model_registry", None
                        )
                        logger.debug(
                            f"GraphQL context: model_registry available = {model_registry is not None}"
                        )
                        if model_registry:
                            user = UserManager.auth(
                                model_registry=model_registry,
                                authorization=auth_header,
                                # A websocket is not a Request (no method or
                                # body); auth reads one only for HTTP.
                                request=(
                                    request
                                    if isinstance(request, StarletteRequest)
                                    else None
                                ),
                            )
                            if user and user.id:
                                context["requester_id"] = user.id
                                logger.debug(
                                    f"GraphQL context: Authenticated JWT user with id={user.id}"
                                )
                            else:
                                logger.debug(
                                    f"GraphQL context: JWT authentication failed, user={user}"
                                )
                    except Exception as e:
                        logger.error(
                            f"Failed to authenticate user from GraphQL context: {e}"
                        )

                # Item 16 — bind a per-request federation response cache and
                # batched-field resolver. The federation extension is
                # optional; degrade silently when it isn't loaded.
                try:
                    from zephyrex.extensions.federation.BLL_Federation_GQL import (
                        BatchedFieldResolver,
                        ResponseCache,
                        bind_batched_resolver,
                        bind_response_cache,
                    )

                    bind_response_cache(ResponseCache())
                    bind_batched_resolver(BatchedFieldResolver())
                except ImportError:
                    pass

                # The requester's credentials hash anchors the cache so two
                # distinct requesters never share cached upstream results.
                # A hash: the context reaches resolvers and extensions, and
                # the raw credential must not.
                context["federation_credentials_hash"] = credentials_hash(
                    api_key or auth_header or ""
                )
                return context

            from zephyrex.lib.Environment import graphql_router_options

            graphql_app = GraphQLRouter(
                schema=model_registry.gql,
                context_getter=get_context,
                # graphql-transport-ws only; the legacy graphql-ws subprotocol
                # is refused (see ModelRegistry's mount).
                subscription_protocols=(GRAPHQL_TRANSPORT_WS_PROTOCOL,),
                # GraphiQL only in development (GRAPHQL_DEV_TOOLS).
                **graphql_router_options(),
            )
            app.include_router(graphql_app, prefix="/graphql")

    # Item 16 — mount the GQL→REST projection routers from federation.
    # Each router exposes one REST route per upstream root field so REST
    # clients can hit a GraphQL upstream without learning GraphQL.
    federation_report = getattr(model_registry, "_federation_report", None)
    if federation_report is not None and federation_report.rest_routers:
        for router in federation_report.rest_routers:
            try:
                app.include_router(router)
            except Exception as exc:
                logger.warning("Failed to mount federation REST router: %s", exc)

    if env("MCP").strip().lower() == "true":
        from zephyrex.lib.MCPBridge import mount_mcp

        mcp_mount = env("MCP_MOUNT_PATH") or "/mcp"
        app.state.mcp = mount_mcp(app, name=env("APP_NAME"), mount_path=mcp_mount)
    valkey_uri = env("VALKEY_URI").strip()
    if valkey_uri:
        try:
            import redis.asyncio as _redis_check  # noqa: F401

            _valkey_importable = True
        except ImportError:
            _valkey_importable = False

        if _valkey_importable:
            app.state._valkey_uri = valkey_uri

            @app.get("/health/valkey", tags=["Health"])
            async def valkey_health():
                client = getattr(app.state, "valkey", None)
                if client is None:
                    return {"status": "DISABLED"}
                try:
                    info = await client.info("server")
                    await client.ping()
                    return {
                        "status": "UP",
                        "version": info.get("redis_version", "unknown"),
                    }
                except Exception as exc:
                    return JSONResponse(
                        status_code=503,
                        content={"status": "DOWN", "error": str(exc)},
                    )

            from zephyrex.lib.ResponseCache import (
                ResponseCacheInvalidationMiddleware,
            )

            # A successful write retires its resource's cached responses
            # before the answer starts; a failed retirement fails that
            # resource's cache closed (lib/ResponseCache.py).
            app.add_middleware(ResponseCacheInvalidationMiddleware)

    model_registry.bind_app(app)
    app.state.draining = False
    app.state.federation_report = federation_report

    # ------------------------------------------------------------------
    # SIGHUP-driven graceful restart (Item 20).
    #
    # On SIGHUP we compute a registry diff against on-disk state and then
    # exit cleanly with code 75 (EX_TEMPFAIL). The supervisor (systemd /
    # k8s / docker --restart=always) interprets that as restart-me and
    # respawns us with the new code on disk. This is the "graceful exit
    # and respawn" fallback explicitly permitted by the Item 20
    # refinement -- true in-process rebind of routers/hooks/services
    # without a process restart is out of scope, because Pydantic
    # validators, SQLAlchemy mappers, and Strawberry schemas all cache
    # class identity at registration time and cannot be re-bound without
    # a full registry rewrite.
    #
    # Tests skip the actual exit (PYTEST_CURRENT_TEST) and rely on the
    # in-process ``rebuild_registry`` helper directly.
    # ------------------------------------------------------------------
    install_sighup_handler(app)

    # ------------------------------------------------------------------
    # 418 I'm a Teapot — honeypot trap for scanner probes.
    #
    # Routes that no legitimate client would hit but automated scanners
    # always try. Returns 418 instead of 404 so: (a) the scanner knows
    # it's been fingerprinted, (b) real 404s stay meaningful, (c) the
    # audit log can alert on 418s as a scanner-presence signal.
    # ------------------------------------------------------------------
    _HONEYPOT_PATHS = [
        "/wp-admin",
        "/wp-login.php",
        "/wp-content",
        "/administrator",
        "/admin.php",
        "/phpmyadmin",
        "/.env",
        "/.git/config",
        "/.git/HEAD",
        "/config.php",
        "/info.php",
        "/phpinfo.php",
        "/server-status",
        "/server-info",
        "/actuator",
        "/actuator/health",
        "/actuator/env",
        "/console",
        "/debug/vars",
        "/debug/pprof",
        "/elmah.axd",
        "/trace.axd",
        "/api/v1/pods",
        "/api/v1/nodes",
        "/_all_dbs",
        "/_config",
        "/solr/admin",
        "/manager/html",
    ]

    async def _honeypot_response(request: Request):
        logger.warning(
            "Honeypot probe: %s %s from %s",
            request.method,
            request.url.path,
            request.client.host if request.client else "unknown",
        )
        return JSONResponse(
            status_code=418,
            content={
                "detail": "I'm a teapot",
                "brew": "short and stout",
                "tip_me_over": "pour me out",
                "documentation": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            },
        )

    for _hp_path in _HONEYPOT_PATHS:
        app.add_api_route(
            _hp_path,
            _honeypot_response,
            methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
            include_in_schema=False,
        )

    # Test all models for PydanticUndefinedType before OpenAPI generation
    def test_all_models_for_undefined_types():
        from zephyrex.lib.Logging import logger

        logger.debug("Testing all models for PydanticUndefinedType...")

        problematic_models = []

        # Get all registered managers and test their models
        for route in app.routes:
            if hasattr(route, "endpoint"):
                endpoint = route.endpoint

                # Check response models
                if hasattr(endpoint, "response_model") and endpoint.response_model:
                    model_class = endpoint.response_model
                    try:
                        # Try to create a minimal instance and call model_dump
                        if hasattr(model_class, "model_fields"):
                            logger.debug(f"Testing model: {model_class.__name__}")
                            # Create empty instance to test model_dump
                            try:
                                test_instance = model_class()
                                test_instance.model_dump()
                                logger.debug(
                                    f"  ✓ {model_class.__name__} serializes OK"
                                )
                            except Exception as e:
                                if "PydanticUndefinedType" in str(e):
                                    logger.error(
                                        f"  ✗ UNDEFINED TYPE ERROR in {model_class.__name__}: {e}"
                                    )
                                    problematic_models.append((model_class, str(e)))

                                    # Inspect the fields
                                    for (
                                        field_name,
                                        field_info,
                                    ) in model_class.model_fields.items():
                                        annotation = field_info.annotation
                                        if (
                                            "PydanticUndefinedType" in str(annotation)
                                            or str(type(annotation))
                                            == "<class 'pydantic_core._pydantic_core.PydanticUndefinedType'>"
                                        ):
                                            logger.error(
                                                f"    UNDEFINED FIELD: {field_name} -> {annotation}"
                                            )
                                else:
                                    logger.debug(
                                        f"  - {model_class.__name__} has other error: {e}"
                                    )
                    except Exception as e:
                        logger.debug(f"  Error testing {model_class}: {e}")

        if problematic_models:
            logger.error(
                f"Found {len(problematic_models)} models with undefined types:"
            )
            for model_class, error in problematic_models:
                logger.error(
                    f"  - {model_class.__name__} from {getattr(model_class, '__module__', 'unknown')}: {error}"
                )
        else:
            logger.debug("No models with undefined types found")

        return problematic_models

    # Override openapi to catch PydanticUndefinedType errors
    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        try:
            from zephyrex.lib.Logging import logger

            # Test all models first (it logs any it finds)
            test_all_models_for_undefined_types()

            logger.debug("Testing OpenAPI schema generation step by step...")

            from fastapi.openapi.utils import get_openapi

            from zephyrex.lib.CustomRoute import custom_route_openapi

            # Try to isolate which part of OpenAPI generation fails
            try:
                logger.debug("Step 2: Generating full schema...")
                # Custom routes say what they take and how they refuse.
                openapi_schema = custom_route_openapi(
                    title=app.title,
                    version=app.version,
                    openapi_version=app.openapi_version,
                    description=app.description,
                    routes=app.routes,
                )

                logger.debug("Step 3: Testing schema serialization...")
                # Try to serialize the schema to JSON to trigger the error
                import json

                from fastapi.encoders import jsonable_encoder

                logger.debug("Step 3a: Converting schema to dict...")
                schema_dict = jsonable_encoder(openapi_schema)

                logger.debug("Step 3b: Converting to JSON...")
                json.dumps(schema_dict)  # raises on what JSON cannot carry

                logger.debug("✓ OpenAPI schema generated successfully")
                app.openapi_schema = openapi_schema
                return app.openapi_schema

            except Exception as step_error:
                logger.error(f"OpenAPI generation failed at step: {step_error}")
                if "PydanticUndefinedType" in str(step_error):
                    logger.error(
                        "The error is in the OpenAPI schema object itself, not the response models"
                    )

                    # Try to find the problematic part by testing schema components
                    logger.info("Testing schema components individually...")

                    try:

                        logger.info("Testing individual routes...")

                        for i, route in enumerate(app.routes):
                            try:
                                if hasattr(route, "path") and hasattr(route, "methods"):
                                    logger.debug(f"Testing route {i}: {route.path}")
                                    # Try to generate OpenAPI for just this route
                                    test_schema = get_openapi(
                                        title="Test",
                                        version="1.0.0",
                                        routes=[route],
                                    )
                                    # Try to serialize it
                                    jsonable_encoder(test_schema)
                            except Exception as route_error:
                                if "PydanticUndefinedType" in str(route_error):
                                    logger.error(
                                        f"PROBLEMATIC ROUTE FOUND: {route.path} - {route.methods}"
                                    )
                                    logger.error(f"Route error: {route_error}")

                                    # Try to inspect the route's details
                                    if hasattr(route, "endpoint"):
                                        endpoint = route.endpoint
                                        logger.error(f"Endpoint: {endpoint}")
                                        if hasattr(endpoint, "response_model"):
                                            logger.error(
                                                f"Response model: {endpoint.response_model}"
                                            )
                                        if hasattr(endpoint, "__annotations__"):
                                            logger.error(
                                                f"Annotations: {endpoint.__annotations__}"
                                            )
                    except Exception as comp_error:
                        logger.error(f"Error testing components: {comp_error}")

                raise step_error

        except Exception as e:
            if "PydanticUndefinedType" in str(e):
                from zephyrex.lib.Logging import logger

                logger.error(
                    f"PydanticUndefinedType error in OpenAPI schema generation: {e}"
                )

                # Return a minimal schema to prevent total failure
                return {
                    "openapi": "3.1.0",
                    "info": {"title": app.title, "version": app.version},
                    "paths": {},
                    "components": {"schemas": {}},
                }
            else:
                raise

    app.openapi = custom_openapi  # type: ignore[method-assign]

    # Item 71b — populate the rate-limit registry from every mounted route
    # whose endpoint carries `@rate_limit(...)` metadata. This runs once at
    # build_app time; subsequent route additions (hot reload, install) must
    # call discover_rate_limited_routes themselves.
    try:
        from zephyrex.lib.InboundSecurity import discover_rate_limited_routes

        registered = discover_rate_limited_routes(app)
        if registered:
            logger.info(f"Item 71 rate-limit: registered {registered} route policies")
    except Exception as exc:
        logger.warning(f"Item 71 rate-limit registry population failed: {exc}")

    # Each request is tested only against the routers whose paths it could
    # match (lib.RouteIndex), not every route of every extension.
    from zephyrex.lib.RouteIndex import index_routes

    logger.debug(f"route index: guarded {index_routes(app)} router(s)")
    return app

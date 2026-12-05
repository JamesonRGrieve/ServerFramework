# SPDX-License-Identifier: AGPL-3.0-or-later
"""SCIM 2.0 provisioning out of the framework: this server is the identity
source, and pushes its users and teams to downstream SCIM service
providers (Slack, Zoom, GitHub Enterprise, any RFC 7644 server).

Each ``scim_target`` provider instance is one service provider: its SCIM
base URL and a write-only bearer token, plus what it is given (a scope
team, whether teams go as groups, ``deactivate`` or ``delete`` for a
removed user, and whether ``userName`` is the email or the username).

Framework changes reach every target on their own: hooks flag the change
(``BLL_SCIMProvider``) and a push runs on the SCIM worker's own thread and
loop (``SCIMWorker``), off the app's. A target
can also be pushed or fully reconciled on demand. Users go as SCIM Users
(``externalId`` is the framework id), teams as Groups whose members are
the target's ids for those users (``SCIMSync``). The complementary
``scim_consumer`` extension takes identities *in* over SCIM.
"""

import asyncio
import functools
from concurrent.futures import Future
from typing import Any, ClassVar, Dict, List, Optional, Set

from fastapi import HTTPException

from zephyrex.extensions.AbstractExtensionProvider import (
    AbstractStaticExtension,
    ability,
)
from zephyrex.extensions.scim_provider.SCIMWorker import QueueFull, SCIMWorker
from zephyrex.lib.Dependencies import Dependencies
from zephyrex.lib.Logging import logger
from zephyrex.logic.BLL_Providers import ProviderInstanceManager
from zephyrex.lib.OffLoop import call_off_loop, off_loop


class EXT_SCIMProvider(AbstractStaticExtension):
    name: ClassVar[str] = "scim_provider"
    version: ClassVar[str] = "2.0.0"
    description: ClassVar[str] = (
        "Push the framework's users and teams to downstream SCIM 2.0 service providers"
    )

    _env: ClassVar[Dict[str, Any]] = {}
    dependencies: ClassVar[Dependencies] = Dependencies([])
    _abilities: ClassVar[Set[str]] = {
        "list_scim_targets",
        "push_scim_target",
        "reconcile_scim_target",
    }

    # Pushes and reconciles run here, off the app's loop (SCIMWorker).
    _worker: ClassVar[SCIMWorker] = SCIMWorker()
    # Hook-started pushes in flight (tests wait on them).
    _pushes: ClassVar[Set["Future[Any]"]] = set()
    # The app's event loop while the app runs: hooks schedule pushes only
    # then. The worker thread can outlive an app that never stopped (an
    # explicit push starts it), so its being alive is not the test.
    _app_loop: ClassVar[Optional[asyncio.AbstractEventLoop]] = None

    @classmethod
    def on_start(cls) -> None:
        try:
            cls._app_loop = asyncio.get_running_loop()
        except RuntimeError:
            cls._app_loop = None
        cls._worker.start()

    @classmethod
    def on_stop(cls) -> None:
        cls._app_loop = None
        cls._worker.stop()

    @classmethod
    def _app_running(cls) -> bool:
        loop = cls._app_loop
        return loop is not None and not loop.is_closed()

    @classmethod
    async def _on_worker(cls, target_id: str, job: Any) -> Dict[str, Any]:
        """``job`` run on the worker for ``target_id``; 503 when its queue
        is full."""
        try:
            future = cls._worker.submit(target_id, job)
        except QueueFull:
            raise HTTPException(
                status_code=503, detail="SCIM work is queued up; try again shortly"
            ) from None
        result: Dict[str, Any] = await asyncio.wrap_future(future)
        return result

    @classmethod
    async def push(cls, registry: Any, target: str) -> Dict[str, Any]:
        """Push ``target``'s pending links (its id or name)."""
        from zephyrex.extensions.scim_provider.SCIMSync import target_instance

        instance = await call_off_loop(target_instance, registry, target)
        return await cls._on_worker(
            str(instance.id), lambda: cls._run(registry, instance, "drain")
        )

    @classmethod
    async def reconcile(cls, registry: Any, target: str) -> Dict[str, Any]:
        """Bring ``target`` (its id or name) fully in line."""
        from zephyrex.extensions.scim_provider.SCIMSync import target_instance

        instance = await call_off_loop(target_instance, registry, target)
        return await cls._on_worker(
            str(instance.id), lambda: cls._run(registry, instance, "reconcile")
        )

    @staticmethod
    async def _run(registry: Any, instance: Any, step: str) -> Dict[str, Any]:
        """On the worker: open a sync run of ``instance`` and take ``step``."""
        from zephyrex.extensions.scim_provider.SCIMSync import SCIMSync

        run = await SCIMSync.open(registry, instance)
        summary = await (run.drain() if step == "drain" else run.reconcile())
        result: Dict[str, Any] = summary.as_dict()
        return result

    @classmethod
    def schedule(cls, registry: Any, targets: List[str]) -> None:
        """Queue a push of each target (their ids) on the worker, without
        waiting. Without a running app, or past the worker's queue, the
        flags wait for the next push or reconcile."""
        if not cls._app_running():
            return
        for target in targets:
            try:
                future = cls._worker.submit(
                    str(target),
                    functools.partial(cls._scheduled, registry, str(target)),
                )
            except (QueueFull, RuntimeError):
                continue  # logged and counted; the links stay flagged
            cls._pushes.add(future)
            future.add_done_callback(cls._pushes.discard)

    @staticmethod
    async def _scheduled(registry: Any, target_id: str) -> Optional[Dict[str, Any]]:
        """A hook's push: a failure is logged, never raised, and the target's
        links stay flagged for the next push or reconcile."""
        from zephyrex.extensions.scim_provider.SCIMSync import target_instance

        try:
            return await EXT_SCIMProvider._run(
                registry, target_instance(registry, target_id), "drain"
            )
        except Exception:
            logger.exception("SCIM push to %s failed; it stays pending", target_id)
            return None

    @classmethod
    def _visible_target(cls, requester_id: str, target: str) -> Any:
        """The registry, once ``requester_id`` is shown to see ``target``."""
        from zephyrex.extensions.scim_provider.SCIMSync import target_instance

        instances = cls.as_requester(ProviderInstanceManager, requester_id)
        instance = target_instance(instances.model_registry, target)
        instances.get(id=instance.id)
        return instances.model_registry

    @classmethod
    @ability("list_scim_targets")
    @off_loop
    def list_scim_targets(cls) -> List[Dict[str, Any]]:
        """The configured SCIM targets: id, name and provider."""
        return cls.instances_of()

    @classmethod
    @ability("push_scim_target")
    async def push_scim_target(cls, requester_id: str, target: str) -> Dict[str, Any]:
        """Push the changes waiting for a target the requester can see."""
        registry = await call_off_loop(cls._visible_target, requester_id, target)
        return await cls.push(registry, target)

    @classmethod
    @ability("reconcile_scim_target")
    async def reconcile_scim_target(
        cls, requester_id: str, target: str
    ) -> Dict[str, Any]:
        """Bring a target the requester can see fully in line with the
        framework's users and teams."""
        registry = await call_off_loop(cls._visible_target, requester_id, target)
        return await cls.reconcile(registry, target)

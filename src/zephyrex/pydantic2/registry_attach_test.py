# SPDX-License-Identifier: AGPL-3.0-or-later
"""``ModelRegistry.attach_to_app`` mounts a registry's routers on an app.

``ep_routers`` maps manager names to routers. ``attach_to_app`` iterated the
dict itself, handing ``include_router`` a manager name, so it failed on the
first router ('str' object has no attribute '_contains_router') and no
registry holding a router could be attached.
"""

from contextlib import contextmanager
from typing import Iterator

from fastapi import FastAPI

from zephyrex.pydantic2.registry import ModelRegistry


@contextmanager
def attached_to(registry: ModelRegistry, app: FastAPI) -> Iterator[FastAPI]:
    """Attach ``registry`` to ``app``, then rebind it to the app it served:
    attaching rebinds the shared test registry and the process's attached
    registry."""
    previous_app = registry.app
    previous_attached = ModelRegistry._attached
    try:
        registry.attach_to_app(app)
        yield app
    finally:
        registry.bind_app(previous_app)
        ModelRegistry._attached = previous_attached


def test_attach_to_app_mounts_every_router(server):
    registry = server.app.state.model_registry
    served = registry.app
    assert registry.ep_routers, "the test registry should hold routers"
    expected = {
        route.path for router in registry.ep_routers.values() for route in router.routes
    }

    with attached_to(registry, FastAPI()) as app:
        mounted = {route.path for route in app.routes}
        assert app.state.model_registry is registry

    assert expected <= mounted
    assert registry.app is served
    assert served.state.model_registry is registry

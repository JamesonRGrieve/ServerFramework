# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model with no ``Update`` schema gets no update surface by default.

The inherited ``update`` validates against ``Model.Update``; without one it
can only fail. Yet the default routes registered ``PUT /{id}`` and the batch
PUT anyway, documented in OpenAPI with the whole model (id and audit fields
included) as their body, and GraphQL generated an ``update<Model>`` mutation.
Now neither REST nor GraphQL offers updates for such a model, unless the
manager writes through its own ``update`` or names its routes itself.
"""

from typing import ClassVar, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from zephyrex.logic.AbstractLogicManager import AbstractBLLManager
from zephyrex.pydantic2.fastapi import (
    AuthType,
    RouterMixin,
    RouteType,
    create_router_from_manager,
)
from zephyrex.pydantic2.fastapi.routes_test import ALL_ROUTES, _network, _Registry
from zephyrex.pydantic2.registry import ModelRegistry
from zephyrex.pydantic2.strawberry.manager import GraphQLManager

UPDATES = {RouteType.UPDATE, RouteType.BATCH_UPDATE}


class LedgerNoteModel(BaseModel):
    """Create, no Update."""

    id: Optional[str] = None
    body: Optional[str] = None

    class Create(BaseModel):
        body: str


setattr(LedgerNoteModel, "Network", _network(LedgerNoteModel, "note", "notes"))


class LedgerPageModel(BaseModel):
    """Create and Update."""

    id: Optional[str] = None
    title: Optional[str] = None

    class Create(BaseModel):
        title: str

    class Update(BaseModel):
        title: Optional[str] = None


setattr(LedgerPageModel, "Network", _network(LedgerPageModel, "page", "pages"))


class NoteManager(AbstractBLLManager, RouterMixin):
    _model: ClassVar[Optional[type]] = LedgerNoteModel
    prefix = "/v1/note"
    auth_type = AuthType.NONE


class PageManager(AbstractBLLManager, RouterMixin):
    _model: ClassVar[Optional[type]] = LedgerPageModel
    prefix = "/v1/page"
    auth_type = AuthType.NONE


class DeclaredNoteManager(AbstractBLLManager, RouterMixin):
    """Names its routes, updates included: that list is authoritative."""

    _model: ClassVar[Optional[type]] = LedgerNoteModel
    prefix = "/v1/declared_note"
    auth_type = AuthType.NONE
    routes_to_register: ClassVar[Optional[List[RouteType]]] = ALL_ROUTES


class OwnUpdateNoteManager(AbstractBLLManager, RouterMixin):
    """Writes through its own update, which needs no Update schema."""

    _model: ClassVar[Optional[type]] = LedgerNoteModel
    prefix = "/v1/own_note"
    auth_type = AuthType.NONE

    def update(self, id, **kwargs):
        return LedgerNoteModel(id=id, **kwargs)


def _write_methods(manager) -> set:
    registry = _Registry(LedgerNoteModel, LedgerPageModel)
    app = FastAPI()
    app.state.model_registry = registry
    app.include_router(create_router_from_manager(manager, registry))
    paths = TestClient(app).get("/openapi.json").json()["paths"]
    return {
        method
        for path, operations in paths.items()
        if path.startswith(manager.prefix + "/") or path == manager.prefix
        for method in operations
        if method in ("put", "patch")
    }


def test_a_model_without_update_gets_no_update_route():
    assert _write_methods(NoteManager) == set()


def test_a_put_to_a_model_without_update_is_not_a_route():
    registry = _Registry(LedgerNoteModel)
    app = FastAPI()
    app.include_router(create_router_from_manager(NoteManager, registry))
    response = TestClient(app).put("/v1/note/n1", json={"note": {"body": "x"}})
    # 405: the path exists (GET, DELETE), the method does not.
    assert response.status_code == 405


@pytest.mark.parametrize(
    "manager", [PageManager, DeclaredNoteManager, OwnUpdateNoteManager]
)
def test_updates_stay_where_they_can_work_or_are_declared(manager):
    assert "put" in _write_methods(manager)


def _graphql_operations(manager):
    registry = ModelRegistry()
    registry.bind(LedgerNoteModel)
    registry.bind(LedgerPageModel)
    registry._locked = True
    return GraphQLManager(registry)._crud_operations(manager)


def test_a_model_without_update_gets_no_update_mutation():
    operations = _graphql_operations(NoteManager)
    assert not operations & UPDATES
    assert RouteType.CREATE in operations and RouteType.GET in operations


@pytest.mark.parametrize(
    "manager", [PageManager, DeclaredNoteManager, OwnUpdateNoteManager]
)
def test_update_mutations_stay_where_they_can_work_or_are_declared(manager):
    assert RouteType.UPDATE in _graphql_operations(manager)


def test_the_hook_layer_wraps_the_inherited_update():
    """The tests above run with update wrapped, as every manager's is: the
    hook layer gives each subclass its own wrapper around the inherited
    update. An identity check against AbstractBLLManager.update read every
    manager as overriding it, so a model without Update got its PUT route
    and update mutations back."""
    import inspect

    assert NoteManager.update is not AbstractBLLManager.update
    assert inspect.unwrap(NoteManager.update) is inspect.unwrap(
        AbstractBLLManager.update
    )


@pytest.mark.parametrize(
    "manager,expected",
    [
        (NoteManager, False),
        (PageManager, True),
        (OwnUpdateNoteManager, True),
    ],
)
def test_serves_updates_sees_through_the_hook_wrapper(manager, expected):
    from zephyrex.pydantic2.fastapi.router import serves_updates

    assert (
        serves_updates(manager, _Registry(LedgerNoteModel, LedgerPageModel)) is expected
    )

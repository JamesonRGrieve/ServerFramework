# SPDX-License-Identifier: AGPL-3.0-or-later
"""A model gives its routes and its client class (SFO #183, #264)."""

from typing import Any

import pytest

from zephyrex.logic.AbstractLogicManager import AbstractBLLManager
from zephyrex.logic.BLL_Auth import TeamModel
from zephyrex.pydantic2.sqlalchemy import DatabaseMixin
from zephyrex.sdk.AbstractSDKHandler import AbstractSDKHandler
from zephyrex.testing.factories import create_user


def test_the_routes_are_the_managers_and_built_once(server: Any) -> None:
    registry = server.app.state.model_registry
    router = TeamModel.EP(registry)
    assert "/v1/team/{id}" in {getattr(route, "path", "") for route in router.routes}
    assert TeamModel.EP(registry) is router


def test_the_client_class_works_against_the_server(server: Any) -> None:
    client_class = TeamModel.SDK()
    assert issubclass(client_class, AbstractSDKHandler)
    assert client_class.__name__ == "TeamSDK"
    assert TeamModel.SDK() is client_class
    user = create_user(server)
    client = client_class("http://testserver", token=user.jwt, http_client=server)
    made = client.create({"name": "Reached from its model"})
    team = made.get("team", made)
    got = client.get(team["id"])
    assert got.get("team", got)["name"] == "Reached from its model"


def test_a_model_without_routes_says_so(server: Any) -> None:
    class Unmanaged(DatabaseMixin):
        pass

    class Internal(DatabaseMixin):
        """Reached through another record, like an invitee: no routes."""

    class InternalManager(AbstractBLLManager):
        pass

    internal: Any = Internal
    internal.Manager = InternalManager
    model: Any
    for model in (Unmanaged, internal):
        with pytest.raises(LookupError, match=model.__name__):
            model.EP(server.app.state.model_registry)
        with pytest.raises(LookupError, match=model.__name__):
            model.SDK()

# SPDX-License-Identifier: AGPL-3.0-or-later
"""A real logout, in an app that keeps sessions, ends the live stream the
signed-out token opened, and only that one."""

from typing import Any

import pytest

from zephyrex.extensions.live_sync import BLL_LiveSync
from zephyrex.extensions.live_sync.BLL_LiveSync import HUB, LiveSyncManager
from zephyrex.extensions.live_sync.BLL_LiveSync_test import Device
from zephyrex.logic.BLL_Auth import UserManager
from zephyrex.logic.RequestAuth import request_auth_scope
from zephyrex.testing.factories import TEST_PASSWORD, authorize_user, create_user
from zephyrex.testing.streams import open_request

CHANNEL = "logout"


async def test_a_logout_ends_the_stream_its_token_opened(
    isolated_extension_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = isolated_extension_server("live_sync,auth_session")
    model_registry = server.app.state.model_registry
    user = create_user(server)
    elsewhere = authorize_user(server, user.email, TEST_PASSWORD)
    manager = LiveSyncManager(requester_id=user.id, model_registry=model_registry)

    async def join(client_id: str, token: str) -> Device:
        # As the route's sign-in does: the request, open as long as the
        # stream, remembers its session as good.
        UserManager.auth(model_registry=model_registry, authorization=f"Bearer {token}")
        response = await manager.events_route(
            request=open_request(token), channel=CHANNEL, client_id=client_id
        )
        device = Device(response.body_iterator)
        assert await device.frame() == ": connected\n\n"
        return device

    monkeypatch.setattr(BLL_LiveSync, "SIGN_IN_RECHECK_SECONDS", 0.0)
    with request_auth_scope():
        laptop = await join("laptop", user.jwt)
        phone = await join("phone", elsewhere)
        await manager._publish(CHANNEL, "tablet", "scroll", {"y": 1})
        for device in (laptop, phone):
            while (message := await device.message())["type"] != "scroll":
                pass
            assert message["data"] == {"y": 1}

        signed_out = server.post(
            "/v1/user/logout", headers={"Authorization": f"Bearer {user.jwt}"}
        )
        assert signed_out.status_code == 204, signed_out.text

        await manager._publish(CHANNEL, "tablet", "scroll", {"y": 2})
        with pytest.raises(StopAsyncIteration):
            while True:
                assert (await laptop.message())["type"] != "scroll"
        while (message := await phone.message())["type"] != "scroll":
            pass
        assert message["data"] == {"y": 2}
        assert HUB.connected(user.id, CHANNEL) == {"phone"}
        await phone.close()

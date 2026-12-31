# SPDX-License-Identifier: AGPL-3.0-or-later
"""Live sync against a real server and database: joining a channel, the first
device becoming main, messages reaching the other devices but not the sender,
claiming control, handing control on when the main device leaves, channels
being private to their user, and the HTTP refusals."""

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from zephyrex.extensions.AbstractEXTTest import ExtensionServerMixin
from zephyrex.extensions.live_sync import BLL_LiveSync
from zephyrex.extensions.live_sync.BLL_LiveSync import (
    DEVICE_QUEUE_SIZE,
    HUB,
    LiveMessageEvent,
    LivePost,
    LiveSyncManager,
)
from zephyrex.extensions.live_sync.EXT_LiveSync import EXT_LiveSync
from zephyrex.logic.BLL_Auth import UserModel
from zephyrex.logic.RootAccess import root_update
from zephyrex.testing.factories import create_user
from zephyrex.testing.QueryProbes import (
    ProbeContext,
    assert_probes_flat,
    iter_custom_routes,
)
from zephyrex.testing.streams import open_request, revoke_token
from zephyrex.testing.WorldCopy import extension_tables

# Named here, not imported, so the limit tests run against the code before
# the settings were declared.
STREAMS_PER_USER_SETTING = "LIVE_SYNC_MAX_STREAMS_PER_USER"
STREAMS_PER_CHANNEL_SETTING = "LIVE_SYNC_MAX_STREAMS_PER_CHANNEL"

# How long a test waits for a frame it expects before failing.
FRAME_TIMEOUT_SECONDS = 5.0


class Device:
    """One open stream on a channel, read frame by frame."""

    def __init__(self, body: AsyncIterator[str]) -> None:
        self._body = body

    async def frame(self) -> str:
        return await asyncio.wait_for(
            self._body.__anext__(), timeout=FRAME_TIMEOUT_SECONDS
        )

    async def message(self) -> dict[str, Any]:
        """The next data frame, skipping comments."""
        while True:
            frame = await self.frame()
            if frame.startswith("data: "):
                parsed: dict[str, Any] = json.loads(frame[len("data: ") :])
                return parsed

    async def presence(self) -> list[dict[str, Any]]:
        while True:
            message = await self.message()
            if message["type"] == "presence":
                devices: list[dict[str, Any]] = message["data"]["devices"]
                return devices

    async def close(self) -> None:
        await self._body.aclose()  # type: ignore[attr-defined]


class TestLiveSync(ExtensionServerMixin):
    extension_class = EXT_LiveSync

    @staticmethod
    def _manager(model_registry: Any, user: Any) -> LiveSyncManager:
        return LiveSyncManager(requester_id=user.id, model_registry=model_registry)

    async def _join(
        self,
        model_registry: Any,
        user: Any,
        channel: str,
        client_id: str,
        label: str | None = None,
        token: str | None = None,
    ) -> Device:
        response = await self._manager(model_registry, user).events_route(
            request=open_request(token),
            channel=channel,
            client_id=client_id,
            label=label,
        )
        device = Device(response.body_iterator)
        assert await device.frame() == ": connected\n\n"
        return device

    @pytest.mark.parametrize("ended_by", ["account disabled", "session revoked"])
    async def test_a_signed_out_users_stream_ends(
        self, server, model_registry, monkeypatch, ended_by
    ):
        user = create_user(server)
        device = await self._join(
            model_registry, user, "prompter-off", "laptop", token=user.jwt
        )
        assert await device.presence()
        monkeypatch.setattr(BLL_LiveSync, "SIGN_IN_RECHECK_SECONDS", 0.0)
        sender = self._manager(model_registry, user)
        await sender._publish("prompter-off", "phone", "scroll", {"y": 1})
        assert (await device.message())["data"] == {"y": 1}
        if ended_by == "session revoked":
            revoke_token(monkeypatch, user.jwt)
        else:
            root_update(UserModel, model_registry, user.id, active=False)
        await sender._publish("prompter-off", "phone", "scroll", {"y": 2})
        with pytest.raises(StopAsyncIteration):
            await device.message()
        assert HUB.connected(user.id, "prompter-off") == set()

    async def test_first_device_is_main_and_messages_skip_the_sender(
        self, model_registry, admin_a
    ):
        laptop = await self._join(
            model_registry, admin_a, "prompter-a", "laptop", "Laptop"
        )
        assert await laptop.presence() == [
            {"client_id": "laptop", "label": "Laptop", "main": True, "connected": True}
        ]

        phone = await self._join(model_registry, admin_a, "prompter-a", "phone")
        devices = {d["client_id"]: d["main"] for d in await phone.presence()}
        assert devices == {"laptop": True, "phone": False}
        assert {d["client_id"] for d in await laptop.presence()} == {"laptop", "phone"}

        manager = self._manager(model_registry, admin_a)
        await manager.post_route(
            channel="prompter-a",
            body=LivePost(client_id="laptop", type="scroll", data={"y": 120}),
        )
        assert await phone.message() == {
            "type": "scroll",
            "sender": "laptop",
            "data": {"y": 120},
        }

        # The sender never hears its own message: its next frame is the phone's.
        await manager.post_route(
            channel="prompter-a",
            body=LivePost(client_id="phone", type="scroll", data={"y": 7}),
        )
        assert await laptop.message() == {
            "type": "scroll",
            "sender": "phone",
            "data": {"y": 7},
        }

        await phone.close()
        await laptop.close()

    async def test_of_devices_joining_at_once_one_is_main(
        self, model_registry, admin_a
    ):
        """Each looks for a main device on a thread of its own, and none sees
        what another has not yet written: they take turns."""
        names = [f"device-{n}" for n in range(6)]
        joined = await asyncio.gather(
            *(self._join(model_registry, admin_a, "prompter-rush", n) for n in names)
        )
        manager = self._manager(model_registry, admin_a)
        devices = manager._devices("prompter-rush", set(names))
        assert len(devices) == len(names)
        assert sum(bool(d.is_main) for d in devices) == 1
        for device in joined:
            await device.close()
        assert not HUB._choosing, "a channel's lock outlives its use"

    async def test_the_loop_runs_no_query(self, model_registry, admin_a):
        """Joining, sending, claiming and leaving query on worker threads:
        every other request on the worker waits for what the loop does."""
        managers = [self._manager(model_registry, admin_a) for _ in range(2)]
        threads: list[int] = []

        def record(*args: Any) -> None:
            threads.append(threading.get_ident())

        event.listen(Engine, "before_cursor_execute", record)
        try:
            response = await managers[0].events_route(
                request=open_request(None), channel="prompter-loop", client_id="laptop"
            )
            device = Device(response.body_iterator)
            assert await device.presence()
            await managers[1].post_route(
                channel="prompter-loop", body=LivePost(client_id="laptop", type="claim")
            )
            await device.close()
        finally:
            event.remove(Engine, "before_cursor_execute", record)
        assert threads and threading.get_ident() not in threads

    # The query probe below takes a fresh channel each call, so it says nothing
    # of the prober's own old devices on one; this test does.
    async def test_a_read_names_the_devices_it_needs(self, model_registry, admin_a):
        """Every window that ever joined keeps a row: listing, joining and
        sending read the connected devices (and the main one), not them all."""
        manager = self._manager(model_registry, admin_a)
        for n in range(12):
            manager.create(
                channel="prompter-stale",
                client_id=f"gone-{n}",
                is_main=n == 0,
            )
        laptop = await self._join(model_registry, admin_a, "prompter-stale", "laptop")
        assert [d["client_id"] for d in await laptop.presence()] == ["laptop"]
        assert [
            d.client_id for d in manager._devices("prompter-stale", {"laptop"})
        ] == ["laptop"]
        with_main = manager._devices("prompter-stale", {"laptop"}, or_main=True)
        assert {d.client_id for d in with_main} == {"laptop", "gone-0"}
        assert manager._devices("prompter-stale", set()) == []
        await manager.post_route(
            channel="prompter-stale",
            body=LivePost(client_id="laptop", type="claim", data={}),
        )
        mains = manager._devices("prompter-stale", set(), or_main=True)
        assert [d.client_id for d in mains] == ["laptop"]
        await laptop.close()

    async def test_claim_moves_control_and_leaving_hands_it_on(
        self, model_registry, admin_a
    ):
        display = await self._join(model_registry, admin_a, "prompter-b", "display")
        await display.presence()
        remote = await self._join(model_registry, admin_a, "prompter-b", "remote")
        await remote.presence()
        await display.presence()

        manager = self._manager(model_registry, admin_a)
        await manager.post_route(
            channel="prompter-b", body=LivePost(client_id="remote", type="claim")
        )
        claimed = {d["client_id"]: d["main"] for d in await display.presence()}
        assert claimed == {"display": False, "remote": True}
        assert manager.devices_route(channel="prompter-b").model_dump()["devices"] == [
            {"client_id": "display", "label": None, "main": False, "connected": True},
            {"client_id": "remote", "label": None, "main": True, "connected": True},
        ]

        await remote.close()
        handed_on = {d["client_id"]: d["main"] for d in await display.presence()}
        assert handed_on == {"display": True}
        await display.close()

    async def test_a_channel_is_private_to_its_user(
        self, model_registry, admin_a, admin_b
    ):
        mine = await self._join(model_registry, admin_a, "shared-name", "a-laptop")
        await mine.presence()
        theirs = await self._join(model_registry, admin_b, "shared-name", "b-laptop")
        # admin_b's device is alone on its own channel of the same name.
        assert await theirs.presence() == [
            {"client_id": "b-laptop", "label": None, "main": True, "connected": True}
        ]

        await self._manager(model_registry, admin_b).post_route(
            channel="shared-name",
            body=LivePost(client_id="b-laptop", type="scroll", data=1),
        )
        await self._manager(model_registry, admin_a).post_route(
            channel="shared-name", body=LivePost(client_id="a-laptop", type="ping")
        )
        # admin_a's stream never saw admin_b's message or presence: the very next
        # thing it hears is its own phone joining.
        other = await self._join(model_registry, admin_a, "shared-name", "a-phone")
        await other.presence()
        heard = await mine.message()
        assert heard["type"] == "presence"
        assert {d["client_id"] for d in heard["data"]["devices"]} == {
            "a-laptop",
            "a-phone",
        }
        for device in (other, theirs, mine):
            await device.close()

    async def test_a_device_that_rejoins_replaces_its_old_stream(
        self, model_registry, admin_a
    ):
        """A reconnecting device (a network blip, a reload) is let back in at once:
        its old stream ends, it keeps leading, and it is listed once."""
        first = await self._join(model_registry, admin_a, "prompter-c", "tablet")
        await first.presence()
        again = await self._join(model_registry, admin_a, "prompter-c", "tablet")
        assert await again.presence() == [
            {"client_id": "tablet", "label": None, "main": True, "connected": True}
        ]
        # The old stream ends; its cleanup leaves the new one in place.
        with pytest.raises(StopAsyncIteration):
            while True:
                await first.frame()
        assert HUB.connected(str(admin_a.id), "prompter-c") == {"tablet"}
        await again.close()

    async def test_a_device_that_falls_behind_is_dropped_not_buffered_forever(
        self, model_registry, admin_a
    ):
        slow = await self._join(model_registry, admin_a, "prompter-d", "slow")
        await slow.presence()
        for index in range(DEVICE_QUEUE_SIZE + 1):
            HUB.deliver(
                LiveMessageEvent(
                    user_id=str(admin_a.id),
                    channel="prompter-d",
                    sender="fast",
                    type="scroll",
                    data=index,
                )
            )
        await asyncio.sleep(0)
        assert "slow" not in HUB.connected(str(admin_a.id), "prompter-d")
        await slow.close()

    async def test_one_channel_holds_a_bounded_number_of_devices(
        self, model_registry, admin_a, monkeypatch
    ):
        """It used to take any number of client ids, each holding a queue and
        a connection open for as long as the client liked."""
        from fastapi import HTTPException

        monkeypatch.setenv(STREAMS_PER_CHANNEL_SETTING, "2")
        held = [
            await self._join(model_registry, admin_a, "capped-a", f"d{n}")
            for n in range(2)
        ]
        try:
            with pytest.raises(HTTPException) as refused:
                await self._join(model_registry, admin_a, "capped-a", "d2")
            assert refused.value.status_code == 429
            assert "d2" not in HUB.connected(str(admin_a.id), "capped-a")
            # A device rejoining replaces its own stream: not refused.
            again = await self._join(model_registry, admin_a, "capped-a", "d0")
            held.append(again)
        finally:
            for device in held:
                await device.close()

    async def test_one_user_holds_a_bounded_number_of_streams(
        self, model_registry, admin_a, monkeypatch
    ):
        from fastapi import HTTPException

        # Three more than any this user already holds (from other tests).
        already = sum(
            len(streams)
            for (owner, _), streams in HUB._streams.items()
            if owner == str(admin_a.id)
        )
        monkeypatch.setenv(STREAMS_PER_USER_SETTING, str(already + 3))
        held = [
            await self._join(model_registry, admin_a, f"capped-u{n}", "phone")
            for n in range(3)
        ]
        try:
            with pytest.raises(HTTPException) as refused:
                await self._join(model_registry, admin_a, "capped-u3", "phone")
            assert refused.value.status_code == 429
        finally:
            for device in held:
                await device.close()

    def test_the_stream_limits_are_declared(self):
        assert EXT_LiveSync._env.get(STREAMS_PER_USER_SETTING) == "64"
        assert EXT_LiveSync._env.get(STREAMS_PER_CHANNEL_SETTING) == "16"

    def test_http_refusals(self, server, admin_a):
        headers = {"Authorization": f"Bearer {admin_a.jwt}"}
        assert server.get("/v1/live/prompter/devices").status_code == 401
        assert (
            server.post(
                "/v1/live/prompter", json={"client_id": "x", "type": "scroll"}
            ).status_code
            == 401
        )
        # Posting before joining the channel.
        assert (
            server.post(
                "/v1/live/never-joined",
                json={"client_id": "ghost", "type": "scroll"},
                headers=headers,
            ).status_code
            == 409
        )
        # The server's own message types are reserved; names are validated.
        assert (
            server.post(
                "/v1/live/prompter",
                json={"client_id": "x", "type": "presence"},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            server.post(
                "/v1/live/prompter",
                json={"client_id": "not ok!", "type": "scroll"},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            server.get("/v1/live/bad%20name/devices", headers=headers).status_code
            == 422
        )
        assert server.get("/v1/live/prompter/devices", headers=headers).json() == {
            "devices": []
        }

    # Query probes (zephyrex.testing.QueryProbes). A copy of the world copies
    # the prober's devices on a channel, client ids and all, so each call
    # joins two devices to a channel of its own. events_route stays in
    # query_probes_pending.json: it streams until the client leaves.
    def test_query_probes_flat_with_unrelated_data(
        self, server, admin_a, model_registry, monkeypatch
    ):
        """Listing a channel's devices and taking control of it read that
        channel's, however many other devices and channels there are."""
        monkeypatch.setattr(HUB, "connected", lambda *_: {"laptop", "phone"})
        manager = self._manager(model_registry, admin_a)

        def joined() -> str:
            channel = f"probe-{uuid.uuid4().hex}"
            manager.create(channel=channel, client_id="laptop", is_main=True)
            manager.create(channel=channel, client_id="phone")
            return channel

        def probe_devices(context: ProbeContext) -> Any:
            listed = context.server.get(
                f"/v1/live/{joined()}/devices", headers=context.headers
            )
            assert len(listed.json()["devices"]) == 2, listed.text
            return listed

        def probe_claim(context: ProbeContext) -> Any:
            return context.server.post(
                f"/v1/live/{joined()}",
                json={"client_id": "phone", "type": "claim"},
                headers=context.headers,
            )

        probes = {
            "LiveSyncManager.devices_route": probe_devices,
            "LiveSyncManager.post_route": probe_claim,
        }
        routes = [r for r in iter_custom_routes(server.app) if r.key in probes]
        assert {route.key for route in routes} == set(probes)
        database = model_registry.database_manager
        assert_probes_flat(
            routes,
            probes,
            ProbeContext(
                server=server,
                user=admin_a,
                team=None,
                entity=None,
                headers={"Authorization": f"Bearer {admin_a.jwt}"},
            ),
            database.engine,
            extension_tables(database.Base.metadata, "live_sync"),
        )

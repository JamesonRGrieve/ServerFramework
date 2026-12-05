# SPDX-License-Identifier: AGPL-3.0-or-later
"""Whose authority an ability acts with: the server's when it is marked so
or takes no requester_id, a user's only when it takes one and is not marked
otherwise (the marker only tightens). A backend of a user's ability must be
told whose call it serves."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, AsyncGenerator, AsyncIterator

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    SERVER_AUTHORITY,
    USER_AUTHORITY,
    _dispatcher,
    _marked_cache,
    ability,
    ability_authority,
    backend_selector,
    implements,
    is_stream,
    loaded_ability,
    takes_requester,
)


class Native:
    name = "native"

    @classmethod
    @ability("for_a_user")
    async def for_a_user(cls, x: int, requester_id: str | None = None) -> str:
        return f"native {x} for {requester_id}"

    @classmethod
    @ability("told_no_one")
    async def told_no_one(cls, x: int) -> str:
        return "native"

    @classmethod
    @ability("a_turn", authority=SERVER_AUTHORITY)
    async def a_turn(cls, requester_id: str | None = None) -> str:
        return "turn"

    @classmethod
    @backend_selector
    def choose(cls, ability_name: str, arguments: dict) -> Any:
        return "remote"


class Blind:
    name = "blind"

    @classmethod
    @implements("native", "for_a_user", "remote")
    async def for_a_user(cls, x: int) -> str:
        return "blind backend"


class Told:
    name = "told"

    @classmethod
    @implements("native", "for_a_user", "remote")
    async def for_a_user(cls, x: int, requester_id: str | None = None) -> str:
        return f"backend {x} for {requester_id}"


def registry(*extensions: type) -> Any:
    _marked_cache.clear()
    return SimpleNamespace(extension_registry=SimpleNamespace(extensions=extensions))


def test_a_user_ability_is_one_told_whose_call_it_is():
    assert ability_authority(Native.for_a_user) == USER_AUTHORITY
    assert takes_requester(Native.for_a_user)


def test_an_ability_told_no_one_acts_as_the_server():
    """Unmarked, but with no requester_id: the signature decides."""
    assert ability_authority(Native.told_no_one) == SERVER_AUTHORITY


def test_the_marker_only_tightens():
    assert ability_authority(Native.a_turn) == SERVER_AUTHORITY
    assert Native.a_turn._ability_info["authority"] == SERVER_AUTHORITY


def test_the_default_marker_is_recorded_as_a_users():
    assert Native.for_a_user._ability_info["authority"] == USER_AUTHORITY


def test_an_unknown_authority_is_refused():
    with pytest.raises(ValueError):
        ability("x", authority="anyone")


def test_a_dispatcher_keeps_the_natives_authority():
    async def select(ability_name: str, arguments: dict) -> Any:
        return None

    dispatch = _dispatcher("for_a_user", Native.for_a_user, {}, select)
    assert ability_authority(dispatch) == USER_AUTHORITY
    turn = _dispatcher("a_turn", Native.a_turn, {}, select)
    assert ability_authority(turn) == SERVER_AUTHORITY


def test_a_backend_never_told_whose_call_it_serves_is_refused():
    with pytest.raises(TypeError, match="take no requester_id"):
        loaded_ability(registry(Native, Blind), "native", "for_a_user")


async def test_a_backend_told_the_user_serves_the_call():
    dispatch = loaded_ability(registry(Native, Told), "native", "for_a_user")
    assert dispatch is not None
    assert await dispatch(2, requester_id="alice") == "backend 2 for alice"


class Streams:
    name = "streams"

    @classmethod
    @ability("opened")
    async def opened(cls, requester_id: str | None = None) -> AsyncIterator[dict]:
        """A coroutine that opens a stream and returns it (as chat_stream)."""

        async def events() -> AsyncIterator[dict]:
            yield {"content": "x"}

        return events()

    @classmethod
    @ability("generated")
    async def generated(cls, requester_id: str | None = None) -> AsyncGenerator:
        yield {"content": "x"}

    @classmethod
    @ability("answered")
    async def answered(cls, requester_id: str | None = None) -> dict:
        return {"content": "x"}


@pytest.mark.parametrize("name", ["opened", "generated"])
def test_a_stream_is_known_by_its_type_whatever_its_name(name):
    assert is_stream(getattr(Streams, name))


def test_one_result_is_no_stream():
    assert not is_stream(Streams.answered)
    assert not is_stream(Native.for_a_user)


def test_a_dispatcher_over_a_stream_is_a_stream():
    async def select(ability_name: str, arguments: dict) -> Any:
        return None

    assert is_stream(_dispatcher("opened", Streams.opened, {}, select))


def test_the_ais_streams_are_streams():
    from zephyrex.extensions.ai.EXT_AI import EXT_AI

    assert is_stream(EXT_AI.chat_stream) and is_stream(EXT_AI.complete_text_stream)
    assert not is_stream(EXT_AI.chat)

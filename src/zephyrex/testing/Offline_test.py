# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tests are offline unless ZEPHYREX_TEST_LIVE=1: a connection beyond this
machine is refused and fails the test (zephyrex.testing.network.offline,
applied to every test by the root conftest). Before it, a test that
forgot its stand-in called the real site and passed or failed with it."""

import os
import socket
from typing import Any, List

import pytest

# TEST-NET-1 (RFC 5737): never this machine, never answered.
BEYOND = ("192.0.2.1", 9)
# Named here, not imported, so this module runs against the code before
# the guard.
LIVE = "ZEPHYREX_TEST_LIVE"

pytestmark = pytest.mark.skipif(
    os.environ.get(LIVE) == "1", reason="the guard stands aside for live runs"
)


def _escaped(request: pytest.FixtureRequest) -> List[Any]:
    """The guard's record for this test, emptied by the caller once the
    escape it provoked is asserted (else the guard fails the test)."""
    try:
        found: List[Any] = request.getfixturevalue("offline")
    except pytest.FixtureLookupError:
        found = []
    return found


def test_a_connection_beyond_this_machine_is_refused(
    request: pytest.FixtureRequest,
) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect(BEYOND)
        refused = ""
    except OSError as error:
        refused = str(error)
    finally:
        sock.close()
    escaped = _escaped(request)
    try:
        assert LIVE in refused, f"the connection went out: {refused!r}"
        assert escaped == [BEYOND]
    finally:
        escaped.clear()


def test_a_refused_connection_still_fails_the_test(
    request: pytest.FixtureRequest,
) -> None:
    """Code that swallows the refusal (a provider turning every error into a
    result) does not hide it: the escape is recorded for teardown."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect_ex(BEYOND)
    except OSError:
        pass
    finally:
        sock.close()
    escaped = _escaped(request)
    try:
        assert escaped == [BEYOND]
    finally:
        escaped.clear()


def test_this_machine_is_reachable(local_http_server: Any) -> None:
    """Loopback (the stand-in HTTP servers, the test databases) is never
    refused."""
    import httpx

    server = local_http_server({"/ping": (200, {}, b"pong")})
    assert httpx.get(f"{server.base_url}/ping", timeout=5).text == "pong"


class _Patched:
    value = "original"


@pytest.fixture(autouse=True)
def _patches_undone_before_this_teardown():
    """A module's own autouse fixture, torn down after the test's
    ``monkeypatch`` (Provenance_test clears a cache this way). The guard
    must not reorder that: before, its use of the shared ``monkeypatch``
    set it up first, so it was undone last."""
    yield
    assert _Patched.value == "original", "the test's patch outlived its teardown"


def test_the_tests_own_patches_are_undone_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_Patched, "value", "patched")
    assert _Patched.value == "patched"


@pytest.mark.parametrize(
    "family, address, local",
    [
        (socket.AF_INET, ("127.0.0.1", 80), True),
        (socket.AF_INET6, ("::1", 80, 0, 0), True),
        (socket.AF_INET, ("localhost", 80), True),
        (socket.AF_INET, ("10.0.0.1", 80), False),
        (socket.AF_INET, ("example.com", 443), False),
        (socket.AF_UNIX, "/run/x.sock", True),
    ],
)
def test_what_counts_as_this_machine(family: int, address: Any, local: bool) -> None:
    from zephyrex.testing.network import _is_local

    assert _is_local(family, address) is local

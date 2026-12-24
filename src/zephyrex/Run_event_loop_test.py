# SPDX-License-Identifier: AGPL-3.0-or-later
"""zephyrex.run() serves on uvloop and httptools, not plain asyncio and h11.

uvicorn picks them through its default ``loop="auto"`` and ``http="auto"``
only when they are installed; an app installed without them ran its event
loop's own calls at 11-15% of a small request (rpg's dev CT, 2026-12-24).
The dependency is ``uvicorn[standard]``; these tests fail if it is lost or
run() starts overriding uvicorn's choice."""

import sys
from typing import Any, Dict

import pytest
import uvicorn
from uvicorn.config import Config

import zephyrex


@pytest.mark.skipif(
    sys.platform in ("win32", "cygwin") or sys.implementation.name != "cpython",
    reason="uvicorn[standard] installs uvloop only on CPython outside Windows",
)
def test_the_default_loop_is_uvloop():
    import uvloop

    factory = Config(app="zephyrex.app:instance", factory=True).get_loop_factory()
    assert factory is not None
    loop = factory()
    try:
        assert isinstance(loop, uvloop.Loop)
    finally:
        loop.close()


def test_the_default_http_protocol_is_httptools():
    from uvicorn.protocols.http.auto import AutoHTTPProtocol
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

    assert AutoHTTPProtocol is HttpToolsProtocol


def test_run_leaves_loop_and_http_to_uvicorn(monkeypatch):
    seen: Dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **kw: seen.update(kw))
    zephyrex.run()
    assert "loop" not in seen
    assert "http" not in seen

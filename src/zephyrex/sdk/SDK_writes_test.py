# SPDX-License-Identifier: AGPL-3.0-or-later
"""What the SDK clients send on a write, and which methods they have.

Regressions (ext audit K1, K2, K3):
- No client sent If-Match, which the server requires on every save
  (``IF_MATCH_REQUIRED``, default true): every update and delete through any
  SDK was a 428. Each write now takes the version it is based on.
- The generated Rust client sent no Authorization header, so every signed-in
  route was a 401.
- Every generated client had the full CRUD set whatever the server served
  (a manager with ``routes_to_register = []`` had nine methods), and none
  had the ``changes`` feed.
- ``RecoveryQuestionSDK.create_recovery_question`` sent ``answer_hash``,
  which the server does not take, so no answer was ever set."""

import logging
from typing import Any, ClassVar, Dict, List, Optional, Tuple

from zephyrex.pydantic2.fastapi import RouterMixin
from zephyrex.pydantic2.fastapi.types import RouteType
from zephyrex.sdk.AbstractSDKHandler import ResourceConfig, ResourceManager
from zephyrex.sdk.SDKModel import extract_resources

VERSION = '"2026-12-08T00:00:00.000001"'


class _Handler:
    """Records each request a resource manager makes."""

    def __init__(self) -> None:
        self.logger = logging.getLogger("sdk-writes-test")
        self.calls: List[Tuple[str, str, Dict[str, Any]]] = []

    def _request(self, method: str, endpoint: str, **kwargs: Any) -> Dict[str, Any]:
        self.calls.append((method, endpoint, kwargs))
        return {}


def _manager() -> Tuple[_Handler, ResourceManager]:
    handler = _Handler()
    config = ResourceConfig(name="widget", name_plural="widgets", endpoint="/v1/widget")
    return handler, ResourceManager(handler, config)  # type: ignore[arg-type]


def _if_match(call: Tuple[str, str, Dict[str, Any]]) -> Optional[str]:
    headers = call[2].get("headers") or {}
    return headers.get("If-Match")


def test_each_python_write_names_its_version() -> None:
    handler, widgets = _manager()
    widgets.update("w-1", {"name": "x"}, if_match=VERSION)
    widgets.delete("w-1", if_match=VERSION)
    widgets.batch_update({"name": "x"}, ["w-1", "w-2"], if_match=VERSION)
    widgets.batch_delete(["w-1", "w-2"], if_match=VERSION)
    assert [_if_match(call) for call in handler.calls] == [VERSION] * 4


def test_the_python_client_reads_the_changes_feed() -> None:
    handler, widgets = _manager()
    widgets.changes(since="2026-12-01T00:00:00Z", after="cursor", limit=50)
    method, endpoint, kwargs = handler.calls[0]
    assert (method, endpoint) == ("GET", "/v1/widget/changes")
    assert kwargs["query_params"] == {
        "since": "2026-12-01T00:00:00Z",
        "after": "cursor",
        "limit": 50,
    }


def test_a_recovery_answer_is_sent_as_the_server_takes_it() -> None:
    from zephyrex.sdk.SDK_Auth import RecoveryQuestionSDK

    handler, questions = _manager()
    sdk = RecoveryQuestionSDK.__new__(RecoveryQuestionSDK)
    sdk.recovery_questions = questions
    sdk.create_recovery_question("u-1", "First pet?", "Rex")
    sent = handler.calls[0][2]["data"]["widget"]
    assert sent["answer"] == "Rex"
    assert "answer_hash" not in sent


class SdkWritesReadOnlyManager(RouterMixin):
    version = "v1"
    routes_to_register: ClassVar[List[RouteType]] = [RouteType.GET, RouteType.LIST]


class SdkWritesActionManager(RouterMixin):
    version = "v1"
    routes_to_register: ClassVar[List[RouteType]] = []


def test_a_client_has_only_the_methods_its_server_serves() -> None:
    read_only, action = extract_resources(
        [SdkWritesActionManager, SdkWritesReadOnlyManager]
    )[::-1]
    assert [op.name for op in read_only.operations] == ["get", "list"]
    assert [op.name for op in action.operations] == []


def test_the_python_generator_emits_only_served_methods() -> None:
    from zephyrex.sdk.SDKGenerator import generate_sdk_handler_for

    source = generate_sdk_handler_for(SdkWritesReadOnlyManager)
    assert "    def get(" in source and "    def list(" in source
    for absent in ("def create(", "def update(", "def delete(", "def search("):
        assert absent not in source, absent
    assert "supports_search=False" in source


def test_the_typescript_client_sends_if_match(monkeypatch, tmp_path) -> None:
    from zephyrex.extensions.meta_sdk_ts.TypeScriptSDKEmitter import (
        SDK_TS_OUTPUT_DIR_ENV,
        generate_typescript_sdk,
    )

    class SdkWritesTsWidgetManager(RouterMixin):
        version = "v1"

    monkeypatch.setenv(SDK_TS_OUTPUT_DIR_ENV, str(tmp_path))
    generate_typescript_sdk(model_registry=[SdkWritesTsWidgetManager])
    runtime = " ".join((tmp_path / "runtime.ts").read_text().split())
    resource = " ".join((tmp_path / "SdkWritesTsWidgetSDK.ts").read_text().split())
    assert 'headers["If-Match"] = init.ifMatch;' in runtime
    assert "update(id: string, data: Record<string, unknown>, ifMatch?: string)" in (
        resource
    )
    assert '{ body: { "sdk_writes_ts_widget": data }, ifMatch }' in resource


def test_the_rust_client_signs_in_and_sends_if_match(monkeypatch, tmp_path) -> None:
    from zephyrex.extensions.meta_sdk_rs.RustSDKEmitter import (
        SDK_RS_OUTPUT_DIR_ENV,
        generate_rust_sdk,
    )

    class SdkWritesRsWidgetManager(RouterMixin):
        version = "v1"

    monkeypatch.setenv(SDK_RS_OUTPUT_DIR_ENV, str(tmp_path))
    generate_rust_sdk(model_registry=[SdkWritesRsWidgetManager])
    client = " ".join((tmp_path / "client.rs").read_text().split())
    resource = " ".join((tmp_path / "sdk_writes_rs_widget.rs").read_text().split())
    assert "builder = builder.bearer_auth(token);" in client
    assert 'builder = builder.header("If-Match", version);' in client
    assert "pub fn with_bearer_token(" in client
    assert "if_match: Option<&str>" in resource
    assert "Some(body), None, if_match).await" in resource

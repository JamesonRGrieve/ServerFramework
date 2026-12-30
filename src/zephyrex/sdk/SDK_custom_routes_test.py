# SPDX-License-Identifier: AGPL-3.0-or-later
"""A manager's own ``@custom_route`` methods reach every generated client.

Follow-up to ext audit K1-K3: the SDK IR knew only CRUD, so routes like a
conversation's participants, a label's attach or a direct message were
missing from the Python, TypeScript and Rust clients. Each JSON route served
over REST and offered to the SDK (``ExposeIn.SDK``) is now an operation: its path parameters as arguments in path
order, its input model as the body, a query map, and on a write the version
sent as If-Match. A route that answers with its own Response (a stream) has
no JSON contract to type and stays out. ``SDK_routes_test`` checks every
operation against the routes a full app serves."""

from typing import Any, Dict, List, Tuple

from pydantic import BaseModel

from zephyrex.extensions.conversations.BLL_Conversations import ConversationManager
from zephyrex.extensions.meta_labels.BLL_Meta_Labels import LabelManager
from zephyrex.extensions.meta_sdk_rs import RustSDKEmitter
from zephyrex.extensions.meta_sdk_ts import TypeScriptSDKEmitter
from zephyrex.lib.CustomRoute import ExposeIn, custom_route
from zephyrex.sdk.SDKGenerator import generate_sdk_handler_for
from zephyrex.sdk.SDKModel import (
    IF_MATCH_ARG,
    custom_operations_for,
    describe_manager,
)


def _ops(manager: Any) -> Dict[str, Any]:
    return {op.name: op for op in custom_operations_for(manager)}


def test_a_custom_route_is_an_operation_with_its_path_parameters() -> None:
    ops = _ops(ConversationManager)
    added = ops["add_participant"]
    assert (added.http_method, added.path_suffix) == (
        "POST",
        "/{conversation_id}/participants",
    )
    assert added.path_params == ("conversation_id",)
    assert [a.name for a in added.args] == [
        "conversation_id",
        "body",
        "query",
        IF_MATCH_ARG,
    ]
    removed = ops["remove_participant"]
    assert removed.path_params == ("conversation_id", "user_id")
    assert not removed.body
    direct = ops["direct_message"]
    assert (direct.path_suffix, direct.path_params) == ("/direct", ())
    assert [a.name for a in direct.args] == ["body", "query", IF_MATCH_ARG]


def test_a_streaming_route_stays_out() -> None:
    assert "events" not in _ops(ConversationManager)


def test_the_resource_carries_its_custom_operations() -> None:
    resource = describe_manager(LabelManager)
    attach = next(op for op in resource.operations if op.name == "attach")
    assert attach.custom
    assert attach.path_params == ("label_id", "target_type", "target_id")


class _Probe(BaseModel):
    value: str


class _Shadowing:
    """A custom ``get_route`` keeps its full name: ``get`` is GET by id."""

    @custom_route(
        method="GET",
        path="/probe",
        output_model=_Probe,
        expose_in=(ExposeIn.REST, ExposeIn.SDK),
    )
    def get_route(self) -> _Probe:
        return _Probe(value="x")

    @custom_route(
        method="GET",
        path="/server-only",
        output_model=_Probe,
        expose_in=(ExposeIn.REST,),
    )
    def server_only_route(self) -> _Probe:
        return _Probe(value="x")

    @custom_route(
        method="GET",
        path="/gql-only",
        output_model=_Probe,
        expose_in=(ExposeIn.GRAPHQL,),
    )
    def graphql_route(self) -> _Probe:
        return _Probe(value="x")


def test_a_name_that_would_shadow_a_standard_operation_is_kept_whole() -> None:
    ops = _ops(_Shadowing)
    assert "get_route" in ops and "get" not in ops
    # A read takes no version.
    assert IF_MATCH_ARG not in {a.name for a in ops["get_route"].args}


def test_a_word_a_language_keeps_names_no_method() -> None:
    """``POST /v1/conversation/import`` made a Python client that did not
    compile."""
    ops = _ops(ConversationManager)
    assert "import_route" in ops and "import" not in ops


def test_a_route_not_served_over_rest_stays_out() -> None:
    assert "graphql" not in _ops(_Shadowing)


def test_a_route_not_offered_to_the_sdk_stays_out() -> None:
    """``ExposeIn.SDK`` is the route's own opt-in; REST alone is a server
    route clients call by hand."""
    assert "server_only" not in _ops(_Shadowing)


def test_typescript_and_rust_interpolate_every_path_parameter() -> None:
    resource = describe_manager(ConversationManager)
    removed = next(op for op in resource.operations if op.name == "remove_participant")
    ts = TypeScriptSDKEmitter._render_method(resource, removed)
    assert "`/v1/conversation/${conversationId}/participants/${userId}`" in ts, ts
    assert "removeParticipant(conversationId: string, userId: string" in ts
    rs = RustSDKEmitter._render_method(resource, removed)
    assert (
        '&format!("/v1/conversation/{}/participants/{}", conversation_id, user_id)'
        in rs
    ), rs


def test_the_python_client_calls_the_route() -> None:
    source = generate_sdk_handler_for(ConversationManager)
    namespace: Dict[str, Any] = {}
    exec(compile(source, "<sdk>", "exec"), namespace)
    (handler,) = [
        value
        for name, value in namespace.items()
        if name.endswith("SDK") and isinstance(value, type)
    ]
    calls: List[Tuple[Any, ...]] = []

    def request(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        calls.append((args, kwargs))
        return {}

    # Only the generated methods are under test: no client or session.
    client: Any = object.__new__(handler)
    client._request = request
    client.add_participant("c-1", {"user_id": "u-2"}, if_match='"v1"')
    client.remove_participant("c-1", "u-2")
    (added_args, added), (removed_args, removed) = calls
    assert added_args == ("POST", "/v1/conversation/c-1/participants")
    assert added["data"] == {"user_id": "u-2"}
    assert added["headers"] == {"If-Match": '"v1"'}
    assert removed_args == ("DELETE", "/v1/conversation/c-1/participants/u-2")
    assert removed["headers"] is None

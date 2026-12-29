# SPDX-License-Identifier: AGPL-3.0-or-later
"""Extension abilities as an agent's tools, behind a default-deny gate.

A tool is one of the agent's ability grants (:class:`AbilityGrant`), named
as :func:`tool_names` gives it. Only an extension's own (static) abilities
are tools: a ``@classmethod`` marked ``@ability`` on the extension class that
performs it. An ability acts for a user through its ``requester_id``; the
invoker fills that in with the identity the turn acts as, so the model never
chooses whose permissions a tool uses, and never sees the parameter.

Access is decided at invocation, not by the tool list the model was shown: a
tool must be granted, and its ability must not be one no agent may use. A
hallucinated or injected tool name is refused like any other ungranted one.

An ability without a ``requester_id`` does not act for a user: it runs with
the server's own authority (its root rotation, its keys). Only ROOT or SYSTEM
may grant one of those to an agent (:func:`may_grant`), checked when the
grant is made and again at every use, so a grant made by anyone else, before
this rule or since, is refused. An ability marked ``authority="open"`` only
reads public data or computes, and anyone may grant it.

Each extension says on its own ``@ability`` what an agent may do with it:
``authority="open"``, ``server_only=(...)`` parameters and
``agent_invocable=False``. The invoker names no other extension's ability or
parameter; AbilityMarkers_test holds every bundled extension to its markers.
"""

import inspect
import json
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Tuple,
    Union,
    get_args,
    get_origin,
)

from fastapi import HTTPException

from zephyrex.extensions.ai_agents.BLL_AI_Agents import IN_AGENT_ABILITY, AbilityGrant
from zephyrex.extensions.AbstractExtensionProvider import (
    USER_AUTHORITY,
    ability_authority,
    agent_invocable,
    is_open_ability,
    is_stream,
    loaded_ability,
    server_only_parameters,
)
from zephyrex.database.StaticPermissions import (
    is_root_id,
    is_server_id,
    is_system_id,
    team_reach_scope,
)
from zephyrex.extensions.ExternalErrors import BaseExternalError
from zephyrex.extensions.oauth_consumer.ConnectedAccounts import (
    Accounts,
    using_accounts,
)
from zephyrex.lib.QueryBudget import query_scope
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop

# Parameters of an ability's calling convention, never the model's to fill.
CALLING_CONVENTION = frozenset({"cls", "self", "requester_id"})
REQUESTER = "requester_id"
# Executor abilities that are not tools: ``thinking_turn`` only types a
# turn's root activity. Every other ability no agent may call says so on its
# own ``@ability(agent_invocable=False)``.
NOT_A_TOOL: frozenset[str] = frozenset({"thinking_turn"})


_JSON_TYPE_OF = {
    str: "string",
    int: "integer",
    float: "number",
    bool: "boolean",
    list: "array",
    dict: "object",
}

ToolArguments = Union[str, Dict[str, Any], None]


class AbilityAccessDenied(Exception):
    """The agent may not use the tool it called."""


class ToolInvocationError(Exception):
    """A permitted tool could not run: unknown, mis-called, or failed."""


def _json_type(annotation: Any) -> Tuple[str, bool]:
    """``annotation``'s JSON schema type, and whether it admits None."""
    origin = get_origin(annotation)
    if origin is Union:
        members = get_args(annotation)
        present = [a for a in members if a is not type(None)]
        inner = _JSON_TYPE_OF.get(present[0], "string") if present else "string"
        return inner, len(present) < len(members)
    if origin is list:
        return "array", False
    if origin is dict:
        return "object", False
    return _JSON_TYPE_OF.get(annotation, "string"), False


def hidden_parameters(method: Callable[..., Any]) -> frozenset:
    """Parameters of ``method`` never the model's: its calling convention
    and those it marks ``server_only``."""
    return CALLING_CONVENTION | server_only_parameters(method)


def ability_to_tool_schema(
    name: str, method: Callable[..., Any], description: Optional[str] = None
) -> Dict[str, Any]:
    """An OpenAI function-tool schema for ``method``, called ``name``.

    The parameters are the method's own, less its calling convention
    (``cls``, ``requester_id``) and any ``*args``/``**kwargs``; those without
    a default, and not Optional, are required. The description is the first
    paragraph of the docstring."""
    properties: Dict[str, Any] = {}
    required: List[str] = []
    for param_name, param in inspect.signature(method).parameters.items():
        if param_name in hidden_parameters(method) or param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        json_type, optional = _json_type(param.annotation)
        properties[param_name] = {"type": json_type}
        if param.default is inspect.Parameter.empty and not optional:
            required.append(param_name)
    doc = (description or inspect.getdoc(method) or "").strip()
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": doc.split("\n\n", 1)[0].strip() if doc else name,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
    }


def acts_for_user(method: Callable[..., Any]) -> bool:
    """Whether ``method`` acts for the user its ``requester_id`` names: it
    takes one and is not marked ``authority="server"`` (the marker only
    tightens; see AbstractExtensionProvider.ability_authority)."""
    return ability_authority(method) == USER_AUTHORITY


def may_grant(
    granted_by: Optional[str],
    extension: str,
    ability: str,
    method: Optional[Callable[..., Any]],
) -> bool:
    """Whether a grant of ``extension``'s ``ability`` made by ``granted_by``
    lets an agent use it: any grant of an ability that acts for a user (or
    is open, or is no static ability at all, so never runs as a tool); only
    ROOT's or SYSTEM's of one that acts with the server's authority."""
    if method is None or acts_for_user(method):
        return True
    if is_open_ability(method):
        return True
    return granted_by is not None and is_server_id(granted_by)


def coerce_arguments(arguments: ToolArguments) -> Dict[str, Any]:
    """A tool call's arguments as a dict (models send a JSON object string)."""
    if arguments is None:
        return {}
    if isinstance(arguments, dict):
        return dict(arguments)
    if not arguments.strip():
        return {}
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as error:
        raise ToolInvocationError(f"Tool arguments were not JSON: {error}") from None
    if not isinstance(parsed, dict):
        raise ToolInvocationError("Tool arguments must be a JSON object")
    return parsed


class AbilityInvoker:
    """Resolves and runs an agent's granted tools, acting as
    ``requester_id``."""

    def __init__(
        self,
        model_registry: Any,
        requester_id: str,
        never_invocable: frozenset[str] = NOT_A_TOOL,
        agent_id: Optional[str] = None,
        accounts: Optional[Accounts] = None,
    ) -> None:
        self.model_registry = model_registry
        self.requester_id = requester_id
        self.never_invocable = never_invocable
        self.agent_id = agent_id
        # The outside accounts connected to the agent: its tools use no other
        # at their providers.
        self.accounts: Accounts = accounts or {}

    def is_allowed(self, tool: str, allowed: Mapping[str, AbilityGrant]) -> bool:
        """Whether ``tool`` is granted, and its ability one an agent may use
        (not named never-invocable here, nor marked so by its extension)."""
        grant = allowed.get(tool)
        if grant is None or grant.name in self.never_invocable:
            return False
        method = self.resolve(grant)
        return method is None or agent_invocable(method)

    def resolve(self, grant: AbilityGrant) -> Optional[Callable[..., Any]]:
        """The extension's ability method the grant names, or None when the
        extension is not loaded or has no such static ability."""
        return loaded_ability(self.model_registry, grant.extension, grant.name)

    @staticmethod
    def grant_permits(
        grant: AbilityGrant, method: Optional[Callable[..., Any]]
    ) -> bool:
        """Whether ``grant``'s granter may let the agent run ``method``
        (see :func:`may_grant`)."""
        return may_grant(grant.granted_by, grant.extension, grant.name, method)

    def offers(self, grant: AbilityGrant, method: Callable[..., Any]) -> bool:
        """Whether a granted, resolved ability is shown to the model as a
        tool: not a stream (a tool call cannot consume one), and its grant
        permits it. Every tool list (build_tools, a turn's schemas) asks
        this, so none offers what invoke would refuse."""
        return (
            not is_stream(method)
            and agent_invocable(method)
            and self.grant_permits(grant, method)
        )

    def build_tools(self, allowed: Mapping[str, AbilityGrant]) -> List[Dict[str, Any]]:
        """Schemas for the granted tools the agent may use and that resolve."""
        tools: List[Dict[str, Any]] = []
        for tool in sorted(allowed):
            if not self.is_allowed(tool, allowed):
                continue
            method = self.resolve(allowed[tool])
            if method is not None and self.offers(allowed[tool], method):
                tools.append(ability_to_tool_schema(tool, method))
        return tools

    async def invoke(
        self, tool: str, arguments: ToolArguments, allowed: Mapping[str, AbilityGrant]
    ) -> Any:
        """Run ``tool`` with the model's ``arguments``, as the requester.

        Raises AbilityAccessDenied for a tool the agent may not use (before
        anything resolves or runs), and ToolInvocationError when a permitted
        tool cannot run or refuses its input, with the reason to tell the
        model."""
        if not self.is_allowed(tool, allowed):
            raise AbilityAccessDenied(f"The agent may not use {tool!r}")
        grant = allowed[tool]
        method = self.resolve(grant)
        if method is None:
            raise ToolInvocationError(f"{tool!r} is not an ability that can run")
        if is_stream(method):
            # A tool call cannot consume a stream, whatever it is named.
            raise AbilityAccessDenied(f"The agent may not use {tool!r}: it streams")
        if not agent_invocable(method):
            raise AbilityAccessDenied(
                f"The agent may not use {tool!r}: its extension allows no agent to"
            )
        if not self.grant_permits(grant, method):
            logger.warning(
                "Agent %s refused %s.%s for %s: it acts with the server's "
                "authority and was granted by %s, not ROOT or SYSTEM",
                self.agent_id,
                grant.extension,
                grant.name,
                self.requester_id,
                grant.granted_by,
            )
            raise AbilityAccessDenied(
                f"The agent may not use {tool!r}: it acts with the server's "
                "authority, and only an administrator may grant it"
            )
        call = coerce_arguments(arguments)
        for hidden in hidden_parameters(method) - {"cls", "self"}:
            call.pop(hidden, None)
        signature = inspect.signature(method)
        if REQUESTER in signature.parameters:
            call[REQUESTER] = self.requester_id
        try:
            signature.bind(**call)
        except TypeError as error:
            raise ToolInvocationError(f"{tool!r} was called wrongly: {error}") from None
        # Marks what the tool does as the agent's own (#277): a message it
        # posts must not wake agents again.
        marked = IN_AGENT_ABILITY.set(True)
        try:
            # A synchronous ability (its manager work is blocking) runs on a
            # worker thread, never on the loop; a coroutine one is awaited.
            # One query budget per ability call, as per HTTP request: an
            # ability that reads a table per item is the N+1 to catch. The
            # requester's team reach is resolved once per call, as per request.
            with query_scope(f"ability {grant.extension}.{grant.name}"):
                with team_reach_scope(), using_accounts(self.accounts):
                    result = await call_off_loop(method, **call)
        except HTTPException as refused:
            raise ToolInvocationError(f"{tool!r} refused: {refused.detail}") from None
        except BaseExternalError as failed:
            raise ToolInvocationError(f"{tool!r} failed: {failed}") from None
        finally:
            IN_AGENT_ABILITY.reset(marked)
        return result

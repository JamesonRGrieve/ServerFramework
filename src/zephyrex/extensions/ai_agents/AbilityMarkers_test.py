# SPDX-License-Identifier: AGPL-3.0-or-later
"""An extension says on its own abilities what an agent may do with them.

The invoker named other extensions' abilities and parameters itself:
OPEN_SERVER_ABILITIES (websearch's, math's, maps', ai's list_ai_models),
SERVER_ONLY (ai's as_user, instance_ids and params, external_vtt's
approved_by) and NEVER_AGENT_INVOCABLE (ai_agents' turns and grants, ai's
streams). A new extension could not open, hide or forbid anything without
editing ai_agents. The ``@ability`` decorator now takes it:

- ``authority="open"``: acts with the server's authority, yet only reads
  public data or computes, so anyone may grant it;
- ``server_only=(...)``: parameters only server code sets, never shown to
  or taken from a model;
- ``agent_invocable=False``: no agent may call it, whoever granted it.

The invoker reads only the markers; its sets are gone. The last tests hold
every bundled extension to them: each entry the sets named is declared by
its own extension, and any ability taking a parameter only the server sets
(as_user, instance_ids, params, approved_by) marks it."""

import ast
import uuid
from pathlib import Path
from typing import Dict, Optional, Set, Tuple

import pytest

from zephyrex.extensions.AbstractExtensionProvider import (
    OPEN_AUTHORITY,
    ability,
    agent_invocable,
    is_open_ability,
    server_only_parameters,
)
from zephyrex.extensions.ai_agents.AbilityInvoker import (
    AbilityAccessDenied,
    AbilityInvoker,
    ability_to_tool_schema,
    may_grant,
)
from zephyrex.extensions.ai_agents.BLL_AI_Agents import AbilityGrant

EXTENSIONS = Path(__file__).resolve().parents[1]

# What the invoker's sets named, now each extension's own markers.
OPEN = {
    ("websearch", "web_search"),
    ("websearch", "fetch_page"),
    ("websearch", "research"),
    ("math", "calculate_expression"),
    ("math", "solve_equation"),
    ("math", "differentiate"),
    ("math", "integrate"),
    ("math", "analyze_statistics"),
    ("math", "create_graph"),
    ("maps", "search_location"),
    ("maps", "geocode"),
    ("maps", "reverse_geocode"),
    ("maps", "get_directions"),
    ("maps", "find_nearby"),
    ("ai", "list_ai_models"),
}
NEVER = {"take_turn", "grant_ability", "chat_stream", "complete_text_stream"}
# Parameters that, wherever an ability takes them, only server code sets.
SERVERS_PARAMETERS = {"as_user", "instance_ids", "params", "approved_by"}


class Probe:
    @classmethod
    @ability("lookup", authority=OPEN_AUTHORITY)
    async def lookup(cls, query: str) -> str:
        return query

    @classmethod
    @ability("act", server_only=("on_behalf_of",))
    async def act(
        cls, requester_id: str, text: str, on_behalf_of: Optional[str] = None
    ) -> Dict[str, Optional[str]]:
        return {"requester": requester_id, "on_behalf_of": on_behalf_of}

    @classmethod
    @ability("forbidden", agent_invocable=False)
    async def forbidden(cls, requester_id: str) -> str:
        return "ran"


def grant(name: str) -> AbilityGrant:
    return AbilityGrant(
        ability_id=str(uuid.uuid4()), name=name, extension="probe", granted_by="u"
    )


def test_the_markers_are_read():
    assert is_open_ability(Probe.lookup) and not is_open_ability(Probe.act)
    assert server_only_parameters(Probe.act) == frozenset({"on_behalf_of"})
    assert server_only_parameters(Probe.lookup) == frozenset()
    assert agent_invocable(Probe.act) and not agent_invocable(Probe.forbidden)


def test_an_unknown_authority_or_a_misnamed_parameter_is_refused():
    with pytest.raises(ValueError):
        ability("x", authority="everyone")
    with pytest.raises(ValueError):

        @ability("y", server_only=("missing",))
        async def y(cls, requester_id: str) -> None: ...


def test_an_open_ability_needs_no_administrators_grant():
    assert may_grant("someone", "probe", "lookup", Probe.lookup)


def test_a_server_only_parameter_is_neither_shown_nor_taken():
    schema = ability_to_tool_schema("act", Probe.act)
    assert set(schema["function"]["parameters"]["properties"]) == {"text"}


async def test_the_invoker_honours_the_markers(monkeypatch):
    invoker = AbilityInvoker(model_registry=None, requester_id="u")
    methods = {"act": Probe.act, "forbidden": Probe.forbidden}
    monkeypatch.setattr(invoker, "resolve", lambda g: methods[g.name])
    allowed = {name: grant(name) for name in methods}
    done = await invoker.invoke(
        "act", {"text": "t", "on_behalf_of": "someone-else"}, allowed
    )
    assert done == {"requester": "u", "on_behalf_of": None}
    assert not invoker.offers(allowed["forbidden"], Probe.forbidden)
    with pytest.raises(AbilityAccessDenied):
        await invoker.invoke("forbidden", {}, allowed)


def declared() -> Tuple[Set[Tuple[str, str]], Dict[str, Set[str]], Set[str], Set[str]]:
    """From every bundled extension's source: open abilities, each
    ability's server-only parameters, abilities no agent may call, and the
    names of every static ability."""
    opened: Set[Tuple[str, str]] = set()
    hidden: Dict[str, Set[str]] = {}
    forbidden: Set[str] = set()
    named: Set[str] = set()
    for path in EXTENSIONS.glob("*/*.py"):
        if path.name.endswith("_test.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and getattr(decorator.func, "id", None) == "ability"
                ):
                    continue
                marks = {k.arg: k.value for k in decorator.keywords}
                if decorator.args:
                    name = ast.literal_eval(decorator.args[0])
                elif "name" in marks:
                    name = ast.literal_eval(marks["name"])
                else:
                    name = node.name
                named.add(name)
                if "authority" in marks and ast.unparse(marks["authority"]) in (
                    "OPEN_AUTHORITY",
                    "'open'",
                ):
                    opened.add((path.parent.name, name))
                if "server_only" in marks:
                    hidden[name] = set(ast.literal_eval(marks["server_only"]))
                if "agent_invocable" in marks and not ast.literal_eval(
                    marks["agent_invocable"]
                ):
                    forbidden.add(name)
                parameters = {a.arg for a in node.args.args + node.args.kwonlyargs}
                missing = (parameters & SERVERS_PARAMETERS) - hidden.get(name, set())
                assert not missing, f"{path.name}: {name} takes {missing} unmarked"
    return opened, hidden, forbidden, named


def test_every_entry_is_declared_by_its_extension():
    opened, _, forbidden, named = declared()
    assert OPEN <= opened
    assert NEVER <= named and NEVER <= forbidden


def test_the_invoker_names_no_other_extensions_ability():
    from zephyrex.extensions.ai_agents import AbilityInvoker as invoker_module

    for gone in ("OPEN_SERVER_ABILITIES", "SERVER_ONLY", "NEVER_AGENT_INVOCABLE"):
        assert not hasattr(invoker_module, gone)

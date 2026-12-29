# SPDX-License-Identifier: AGPL-3.0-or-later
"""One agent turn: the thinking-turn loop over one InvocationInstance.

1. The system prompt is the agent's context prompts (or a default) with the
   turn's state filled in; the model is offered the agent's granted tools.
   Text from outside the server's own (the payload, memories, the last
   thought, in-band tool results) never goes in the system prompt: it is
   fenced as untrusted data (``UntrustedText``) in the turn's user message,
   and a placeholder for it in a template says where it is.
2. The model is called, and each tool it asks for is run, until it answers
   without asking or ``max_steps`` round trips have passed.
3. Every tool call is a child Activity of the turn's root ``thinking_turn``
   Activity; the root records the model's reasoning and final answer.
4. ``speak`` (posting a message), ``memorize``, ``trim``, ``recall`` and
   ``abilities`` are performed here, since they need the turn; every other
   tool is an extension ability run by :class:`AbilityInvoker`.
5. The instance records running, then succeeded or failed.

The turn acts as the agent's owner: tools, messages, memories and the turn's
activities are theirs, under their permissions. The turn's lifecycle is the
server's bookkeeping, written as ROOT once the requester has been shown to
see the instance.

The model transport (``chat_fn``) defaults to native chat over the provider
instances the agent is pinned to (``ProviderInstanceAgent``, restricted by
``ProviderInstanceAgentAbility``), or, pinned to none, its rotation; a
caller may hand in another implementing the same contract.
"""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
)

from fastapi import HTTPException

from zephyrex.extensions.ai.UsableInstances import usable_instances
from zephyrex.extensions.ai_agents.AbilityInvoker import (
    AbilityAccessDenied,
    AbilityInvoker,
    ToolInvocationError,
    ability_to_tool_schema,
    coerce_arguments,
)
from zephyrex.extensions.ai_agents.ManagerAccess import ManagerAccess
from zephyrex.extensions.ai_agents.BLL_AI_Agents import (
    EXTENSION_NAME,
    REPLY_ENDED,
    REPLY_STARTED,
    RUNNING,
    AbilityGrant,
    ActivityManager,
    ActivityState,
    AgentAbilityManager,
    AgentContextPromptManager,
    AgentManager,
    AgentAccountManager,
    AgentMemoryManager,
    ConversationAgentManager,
    InvocationInstanceManager,
    InvocationTriggerManager,
    ProviderInstanceAgentAbilityManager,
    ProviderInstanceAgentManager,
    tool_names,
)
from zephyrex.extensions.ai_agents.BLL_AI_ExtensionRules import switched_off
from zephyrex.extensions.ai_agents.ConversationTags import (
    META_LABELS,
    chosen_tags,
    put_tags,
    tag_question,
)
from zephyrex.lib.UntrustedText import UNTRUSTED_NOTICE, untrusted
from zephyrex.extensions.ai_memories.BLL_AI_Memories import MemoryManager
from zephyrex.extensions.conversations.BLL_Conversations import MessageModel, announce
from zephyrex.extensions.ExternalErrors import (
    BaseExternalError,
    PermanentExternalError,
)
from zephyrex.lib.Environment import env
from zephyrex.lib.Logging import logger
from zephyrex.lib.OffLoop import call_off_loop
from zephyrex.logic.BLL_Extensions import AbilityManager, ExtensionManager
from zephyrex.logic.BLL_Providers import RotationManager
from zephyrex.logic.RequestPriority import AGENT, calling_as
from zephyrex.logic.RootAccess import live_row

# The model transport: (messages, tools) -> {"message": {role, content,
# tool_calls, reasoning}, ...}. Failures raise (typed external errors).
ChatTransport = Callable[
    [List[Dict[str, Any]], Optional[List[Dict[str, Any]]]], Awaitable[Dict[str, Any]]
]
ToolCall = Tuple[Optional[str], Optional[str], Any]

# Long-term memories a recall returns, and that a turn's prompt carries.
RECALL_LIMIT = 5
PROMPT_MEMORY_LIMIT = 10
RECENT_TURNS = 5

# Model <-> tool round trips a turn may take before it must conclude.
DEFAULT_MAX_STEPS = 8
# Tool calls a turn runs, however many its model's replies list: the rest
# are refused unrun.
MAX_TOOL_CALLS_PER_TURN = 32
# The most of one tool's result a turn keeps (in its messages and its
# activity); the rest is cut, saying how much.
MAX_TOOL_RESULT_CHARACTERS = 20_000

THINKING_TURN_ABILITY = "thinking_turn"
SPEAK_ABILITY = "speak"
MEMORIZE_ABILITY = "memorize"
TRIM_ABILITY = "trim"
RECALL_ABILITY = "recall"
ABILITIES_ABILITY = "abilities"
SELF_ABILITIES = frozenset(
    {SPEAK_ABILITY, MEMORIZE_ABILITY, TRIM_ABILITY, RECALL_ABILITY, ABILITIES_ABILITY}
)

# Reserved short-term memory keys hold the executor's working state (the
# abilities discovered with `abilities`); they surface through their own
# placeholder, never as the agent's notes.
RESERVED_MEMORY_PREFIX = "__"
SEARCHED_ABILITIES_KEY = "__searched_abilities__"

NATIVE = "native"
IN_BAND = "in_band"
IN_BAND_CALL = re.compile(r"```tool\b\s*(.*?)```", re.DOTALL)
# A ``{{KEY}}`` (tried first) or a ``{KEY}`` placeholder in a prompt template.
PLACEHOLDER = re.compile(
    r"\{\{(?P<double>[A-Za-z_][A-Za-z0-9_]*)\}\}|\{(?P<single>[A-Za-z_][A-Za-z0-9_]*)\}"
)

# Placeholders whose values are text from outside the server's own, and the
# name each is fenced under in the turn's user message. The payload's two
# (the payload, and the sensory inputs that repeat it) fence it once, as
# "payload"; the others are fenced only when the template names them.
UNTRUSTED_PLACEHOLDERS: Dict[str, str] = {
    "ADDITIONAL_CONTEXT": "payload",
    "SENSORY_INPUTS": "payload",
    "AGENT_MEMORY": "long-term memory",
    "SHORT_TERM_MEMORIES": "short-term memory",
    "PREVIOUS_THOUGHT": "previous thought",
}
PAYLOAD = "payload"
NOTHING_TO_FENCE = frozenset({"", "none", "{}"})
NO_PAYLOAD = "Take your turn."

# Used when the agent has no context prompts; the same {VARIABLE}s as a
# configured thinking-turn prompt, so state is filled in either way.
DEFAULT_THINKING_TURN_PROMPT = (
    "You are an autonomous agent taking one turn. Think about the current state, "
    "then act only through the tools you have been granted; you may call several, "
    "and each result returns before you continue. Speaking to a person is the "
    "`speak` tool and is optional — if you have nothing worth their attention, do "
    "not call it and simply end the turn. Be economical: a turn that concludes "
    "nothing needs doing is a good turn.\n\n"
    "Current time: {CURRENT_TIME}\n"
    "Who invoked you: {INVOCATION_CONTEXT}\n"
    "Recent activity: {RECENT_ACTIVITY}\n"
    "Relevant memory: {AGENT_MEMORY}\n"
    "{ADDITIONAL_CONTEXT}"
)


class TurnContext:
    """What a turn's tools need: the instance, its root activity, the agent,
    who it acts as, and what it may use."""

    def __init__(
        self,
        instance: Any,
        root: Any,
        agent: Any,
        acting: str,
        allowed: Dict[str, AbilityGrant],
        invoker: AbilityInvoker,
    ) -> None:
        self.instance = instance
        self.root = root
        self.agent = agent
        self.acting = acting
        self.allowed = allowed
        self.invoker = invoker
        # The turn's user message: its untrusted text, fenced.
        self.context = NO_PAYLOAD

    def ability_id(self, tool: Optional[str]) -> str:
        """The Ability an activity for ``tool`` is typed by: the grant's,
        else (an ungranted call) the turn's own."""
        grant = self.allowed.get(tool or "")
        return grant.ability_id if grant else str(self.root.ability_id)

    def self_ability(self, tool: str) -> Optional[str]:
        """The executor ability ``tool`` names, if it names one."""
        grant = self.allowed.get(tool)
        if grant and grant.extension == EXTENSION_NAME and grant.name in SELF_ABILITIES:
            return grant.name
        return None


class AgentTurnExecutor(ManagerAccess):
    """Runs turns as ``requester_id``, who must see the turn's instance."""

    def __init__(
        self,
        model_registry: Any,
        requester_id: str,
        chat_fn: Optional[ChatTransport] = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        tool_mode: str = NATIVE,
    ) -> None:
        self.model_registry = model_registry
        self.requester_id = requester_id
        self._chat_fn_override = chat_fn
        self.max_steps = max_steps
        # NATIVE passes a tools=[...] catalog and reads structured tool_calls;
        # IN_BAND passes none and parses ```tool JSON blocks from the text,
        # for models without native function-calling.
        self.tool_mode = tool_mode

    async def run(self, invocation_instance_id: str) -> Dict[str, Any]:
        """Run the turn and return a summary. A failed turn is recorded on
        its instance (status 'failed', error) and returned, never raised, so
        one bad turn never stops what scheduled it. Every read and write of
        the turn's records runs off the event loop."""
        instance, lifecycle, conversation_id = await call_off_loop(
            self._begin, invocation_instance_id
        )
        outcome = await self._recorded(instance, lifecycle)
        if conversation_id:
            await call_off_loop(
                announce, conversation_id, REPLY_ENDED, instance.trigger_message_id
            )
            if outcome["status"] == "succeeded":
                await self._keep_tags(instance)
        return outcome

    async def _keep_tags(self, instance: Any) -> None:
        """Bring the conversation's tags up to date, for an agent that keeps
        them. The turn has ended: a failure here is logged, no more."""
        try:
            with calling_as(AGENT):
                agent = await call_off_loop(
                    self._as(AgentManager, self.requester_id).get, id=instance.agent_id
                )
                if not agent.keeps_tags:
                    return
                acting = agent.user_id or self.requester_id
                off = await call_off_loop(
                    switched_off, self.model_registry, agent.team_id, acting
                )
                if META_LABELS in off:
                    return
                question = await call_off_loop(
                    tag_question,
                    self.model_registry,
                    acting,
                    instance.trigger_message_id,
                )
                if question is None:
                    return
                conversation_id, named, messages = question
                chat_fn = self._chat_fn_override or self._make_rotation_chat(
                    agent, acting
                )
                answer = (await chat_fn(messages, None))["message"].get("content")
                wanted = chosen_tags(answer, named)
                if wanted is None:
                    logger.warning(
                        "Agent %s named no tags for conversation %s",
                        agent.id,
                        conversation_id,
                    )
                    return
                await call_off_loop(
                    put_tags,
                    self.model_registry,
                    acting,
                    str(agent.id),
                    conversation_id,
                    wanted,
                )
        except Exception:  # the task-runner boundary, as for the turn itself
            logger.exception("Turn %s: the tags were not updated", instance.id)

    async def _recorded(self, instance: Any, lifecycle: Any) -> Dict[str, Any]:
        """The turn taken, and how it ended recorded on its instance."""
        try:
            with calling_as(AGENT):
                summary = await self._run_turn(instance)
        except (BaseExternalError, HTTPException, ToolInvocationError) as failed:
            reason = failed.detail if isinstance(failed, HTTPException) else str(failed)
            failure: Dict[str, Any] = await call_off_loop(
                self._failed, lifecycle, instance.id, str(reason)
            )
            return failure
        except Exception:  # the task-runner boundary: record, never propagate
            logger.exception("Agent turn %s failed", instance.id)
            crashed: Dict[str, Any] = await call_off_loop(
                self._failed, lifecycle, instance.id, "internal error"
            )
            return crashed
        await call_off_loop(
            lifecycle.update,
            id=instance.id,
            status="succeeded",
            completed_at=datetime.now(timezone.utc),
        )
        return {"status": "succeeded", **summary}

    def _begin(self, invocation_instance_id: str) -> Tuple[Any, Any, Optional[str]]:
        """The turn's instance, marked running, the manager that records its
        lifecycle, and the conversation whose message it answers, if it
        does: whoever follows that one is told."""
        instance = self._as(InvocationInstanceManager, self.requester_id).get(
            id=invocation_instance_id
        )
        answered = None
        if instance.trigger_message_id:
            answered = live_row(
                MessageModel,
                self.model_registry,
                where=lambda db: [db.id == instance.trigger_message_id],
            )
        lifecycle = self._bookkeeping(InvocationInstanceManager)
        lifecycle.update(
            id=instance.id, status=RUNNING, started_at=datetime.now(timezone.utc)
        )
        if answered is None:
            return instance, lifecycle, None
        announce(answered.conversation_id, REPLY_STARTED, answered.id)
        return instance, lifecycle, str(answered.conversation_id)

    @staticmethod
    def _failed(lifecycle: Any, instance_id: str, reason: str) -> Dict[str, Any]:
        logger.warning("Agent turn %s failed: %s", instance_id, reason)
        lifecycle.update(
            id=instance_id,
            status="failed",
            error=reason,
            completed_at=datetime.now(timezone.utc),
        )
        return {"status": "failed", "error": reason}

    async def _run_turn(self, instance: Any) -> Dict[str, Any]:
        turn, activities, system_prompt, tools = await call_off_loop(
            self._prepare_turn, instance
        )
        agent, acting, root = turn.agent, turn.acting, turn.root
        in_band = self.tool_mode == IN_BAND
        chat_fn = self._chat_fn_override or self._make_rotation_chat(agent, acting)
        return await self._converse(
            turn, activities, root, system_prompt, tools, in_band, chat_fn
        )

    def _prepare_turn(self, instance: Any) -> Tuple[TurnContext, Any, str, Any]:
        """Everything a turn reads before it asks the model: the agent, its
        grants, the turn's root activity, its prompt and its tools."""
        agent = self._as(AgentManager, self.requester_id).get(id=instance.agent_id)
        acting = agent.user_id or self.requester_id
        allowed = tool_names(self._as(AgentAbilityManager, acting).usable(agent))
        invoker = AbilityInvoker(
            model_registry=self.model_registry,
            requester_id=acting,
            agent_id=agent.id,
            accounts=self._as(AgentAccountManager, acting).by_provider(agent.id),
        )
        activities = self._as(ActivityManager, acting)
        root = activities.create(
            invocation_instance_id=instance.id,
            ability_id=ensure_ability(self.model_registry, THINKING_TURN_ABILITY),
            title="Thinking turn",
            body="",
        )
        turn = TurnContext(instance, root, agent, acting, allowed, invoker)

        in_band = self.tool_mode == IN_BAND
        system_prompt, turn.context = self._turn_prompts(agent, instance, acting)
        tools = None if in_band else self._build_tools(turn)
        if in_band:
            system_prompt += self._in_band_tool_instructions(turn)
        return turn, activities, system_prompt, tools

    async def _converse(
        self,
        turn: TurnContext,
        activities: Any,
        root: Any,
        system_prompt: str,
        tools: Any,
        in_band: bool,
        chat_fn: ChatTransport,
    ) -> Dict[str, Any]:
        """Ask the model, run the tools it calls, until it calls none or
        the turn's step limit; the turn's summary."""
        instance = turn.instance
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": turn.context},
        ]
        final_content = ""
        final_reasoning = ""
        spoke = False
        tool_calls_made = 0

        for _step in range(self.max_steps):
            message = (await chat_fn(messages, tools))["message"]
            content = message.get("content")
            final_reasoning = message.get("reasoning") or final_reasoning
            messages.append(self._assistant_message_dict(message))
            calls: List[ToolCall]
            if in_band:
                calls = self._parse_in_band_calls(content)
                if content:
                    final_content = self._strip_tool_blocks(content) or final_content
            else:
                calls = [
                    (c.get("id"), c.get("name"), c.get("arguments"))
                    for c in (message.get("tool_calls") or [])
                ]
                if content:
                    final_content = content
            if not calls:
                break

            in_band_results: List[str] = []
            for call_id, name, arguments in calls:
                if tool_calls_made >= MAX_TOOL_CALLS_PER_TURN:
                    result, did_speak = (
                        f"Refused: this turn has made its {MAX_TOOL_CALLS_PER_TURN} "
                        "tool calls; conclude it.",
                        False,
                    )
                else:
                    tool_calls_made += 1
                    result, did_speak = await self._dispatch_tool(name, arguments, turn)
                result = bounded(result)
                spoke = spoke or did_speak
                if in_band:
                    in_band_results.append(untrusted(f"{name} result", result))
                else:
                    messages.append(
                        {"role": "tool", "tool_call_id": call_id, "content": result}
                    )
            if in_band:
                # Without native tools there is no tool role: the results
                # come back as the next user message.
                messages.append(
                    {
                        "role": "user",
                        "content": "Tool results:\n" + "\n".join(in_band_results),
                    }
                )

        body = "\n\n".join(
            section.strip()
            for section in (final_reasoning, final_content)
            if section and section.strip()
        )
        await call_off_loop(activities.update, id=root.id, body=body or "(no output)")
        return {
            "instance_id": instance.id,
            "root_activity_id": root.id,
            "spoke": spoke,
            "tool_calls": tool_calls_made,
            "answer": final_content.strip(),
        }

    def _record(
        self, turn: TurnContext, tool: str, title: str, body: str, state: ActivityState
    ) -> None:
        self._as(ActivityManager, turn.acting).create(
            invocation_instance_id=turn.instance.id,
            ability_id=turn.ability_id(tool),
            parent_id=turn.root.id,
            title=title,
            body=body,
            state=state,
        )

    async def _dispatch_tool(
        self, name: Optional[str], arguments: Any, turn: TurnContext
    ) -> Tuple[str, bool]:
        """Run one tool call: ``(what to tell the model, whether it spoke)``.

        A call the agent may not make is refused, recorded and told to the
        model; a tool that cannot run is recorded as an error and its reason
        told to the model; neither ends the turn."""
        if not name:
            return "Tool call refused: it named no ability.", False
        if not turn.invoker.is_allowed(name, turn.allowed):
            await call_off_loop(
                self._record,
                turn,
                name,
                f"Denied: {name}",
                f"The agent may not use {name}",
                ActivityState.ERROR,
            )
            return f"Refused: you are not permitted to use {name}.", False
        try:
            args = coerce_arguments(arguments)
            performed = turn.self_ability(name)
            if performed == SPEAK_ABILITY:
                return await self._do_speak(args, turn, name)
            if performed is not None:
                return await self._do_self(performed, args, turn, name), False
            outcome = bounded(
                self._stringify(await turn.invoker.invoke(name, args, turn.allowed))
            )
        except AbilityAccessDenied as denied:
            await call_off_loop(
                self._record,
                turn,
                name,
                f"Denied: {name}",
                str(denied),
                ActivityState.ERROR,
            )
            return f"Refused: {denied}", False
        except ToolInvocationError as failed:
            await call_off_loop(
                self._record, turn, name, name, str(failed), ActivityState.ERROR
            )
            return f"Failed: {failed}", False
        await call_off_loop(
            self._record, turn, name, name, outcome, ActivityState.SUCCESS
        )
        return outcome, False

    async def _do_self(
        self, ability: str, args: Dict[str, Any], turn: TurnContext, tool: str
    ) -> str:
        if ability == ABILITIES_ABILITY:
            found: str = await call_off_loop(self._do_abilities, args, turn, tool)
            return found
        if ability == MEMORIZE_ABILITY:
            result = await self._do_memorize(args, turn)
        elif ability == TRIM_ABILITY:
            result = await call_off_loop(self._do_trim, args, turn)
        else:
            result = await self._do_recall(args, turn)
        await call_off_loop(
            self._record, turn, tool, ability, result, ActivityState.SUCCESS
        )
        return result

    async def _do_speak(
        self, args: Dict[str, Any], turn: TurnContext, tool: str
    ) -> Tuple[str, bool]:
        """Post the agent's message, as the agent, in the conversation the
        turn is about, or the one named if the agent may speak there (see
        :meth:`_speakable_conversations`)."""
        text = args.get("message") or args.get("content") or args.get("body") or ""
        if not text:
            return "Nothing was said (empty message).", False
        spoken: Tuple[str, bool] = await call_off_loop(
            self._speak, args, turn, tool, text
        )
        return spoken

    def _speak(
        self, args: Dict[str, Any], turn: TurnContext, tool: str, text: str
    ) -> Tuple[str, bool]:
        from zephyrex.extensions.conversations.BLL_Conversations import MessageManager

        speakable = self._speakable_conversations(turn)
        asked = args.get("conversation_id")
        if asked and str(asked) not in speakable:
            # Text the model read anywhere may name a conversation: it
            # speaks only where the turn is, or where the agent sits.
            raise ToolInvocationError(
                f"speak refused: {asked} is not a conversation this agent "
                "takes part in"
            )
        conversation_id = str(asked) if asked else next(iter(speakable), None)
        if not conversation_id:
            self._record(turn, tool, SPEAK_ABILITY, text, ActivityState.WARNING)
            return "No conversation available to speak into; message not sent.", False
        try:
            self._as(MessageManager, turn.acting).create_agent_message(
                conversation_id=conversation_id,
                content=text,
                **self._reply_branch(turn, conversation_id),
            )
        except HTTPException as refused:
            raise ToolInvocationError(f"speak refused: {refused.detail}") from None
        self._record(turn, tool, SPEAK_ABILITY, text, ActivityState.SUCCESS)
        return "Message sent.", True

    def _reply_branch(self, turn: TurnContext, conversation_id: str) -> Dict[str, Any]:
        """The branch the turn's answer goes in: the one it was asked for,
        else its message's, though the conversation went to another one
        since. Nothing for a conversation the turn isn't about: the agent
        speaks in the branch that one is on."""
        instance = turn.instance
        if not instance.trigger_message_id:
            return {}
        asked = live_row(
            MessageModel,
            self.model_registry,
            where=lambda db: [db.id == instance.trigger_message_id],
        )
        if asked is None or str(asked.conversation_id) != conversation_id:
            return {}
        return {"branch_id": instance.reply_branch_id or asked.branch_id}

    def _long_term(self, acting: str) -> MemoryManager:
        """Long-term memory (the ai_memories store), kept for the agent's
        owner."""
        manager: MemoryManager = self._as(MemoryManager, acting)
        return manager

    def _short_term(self, acting: str) -> AgentMemoryManager:
        manager: AgentMemoryManager = self._as(AgentMemoryManager, acting)
        return manager

    async def _do_memorize(self, args: Dict[str, Any], turn: TurnContext) -> str:
        """Short-term (keyed working memory) by default; long-term (the
        ai_memories store) when ``long``."""
        key = args.get("key") or None
        content = args.get("body") or args.get("content") or ""
        if not content:
            return "Nothing memorized (empty content)."
        if key and str(key).startswith(RESERVED_MEMORY_PREFIX):
            return f"Nothing memorized: keys starting {RESERVED_MEMORY_PREFIX!r} are reserved."
        try:
            if args.get("long"):
                await self._long_term(turn.acting).keep(turn.agent.id, content, key=key)
                return f"Stored to long-term memory{f' under {key!r}' if key else ''}."
            if not key:
                return "Short-term memory requires a key."
            await call_off_loop(
                self._short_term(turn.acting).remember, turn.agent.id, key, content
            )
        except HTTPException as refused:
            return f"Nothing memorized: {refused.detail}"
        return f"Remembered {key!r} in short-term memory."

    def _do_trim(self, args: Dict[str, Any], turn: TurnContext) -> str:
        keys = args.get("memories") or args.get("keys") or []
        if isinstance(keys, str):
            keys = [keys]
        keys = [k for k in keys if not str(k).startswith(RESERVED_MEMORY_PREFIX)]
        removed = self._short_term(turn.acting).forget(turn.agent.id, list(keys))
        return (
            f"Trimmed {removed} short-term memory entr{'y' if removed == 1 else 'ies'}."
        )

    async def _do_recall(self, args: Dict[str, Any], turn: TurnContext) -> str:
        query = args.get("search") or args.get("query") or args.get("about") or ""
        found = await self._long_term(turn.acting).recall(
            turn.agent.id, str(query), RECALL_LIMIT
        )
        if not found:
            return "(no matching long-term memories)"
        return "\n".join(f"- {memory.content}" for memory in found)

    def _do_abilities(self, args: Dict[str, Any], turn: TurnContext, tool: str) -> str:
        """The tools the agent may use, optionally those whose name or
        description contains ``search``; what is found is kept (under the
        reserved short-term key) for later turns' prompts."""
        search = str(args.get("search") or args.get("query") or args.get("about") or "")
        needle = search.strip().lower()
        matches = [
            d
            for d in self._discoverable_abilities(turn)
            if not needle
            or needle in d["name"].lower()
            or needle in d["description"].lower()
        ]
        if matches:
            self._remember_searched_abilities(turn, matches)
            names = ", ".join(d["name"] for d in matches)
            body = (
                f"Discovered {len(matches)} abilit{'y' if len(matches) == 1 else 'ies'}: "
                f"{names}\n{json.dumps(matches)}"
            )
        elif needle:
            body = f"No abilities matched {search!r}."
        else:
            body = "No abilities are currently available to you."
        self._record(turn, tool, ABILITIES_ABILITY, body, ActivityState.SUCCESS)
        return json.dumps(matches)

    def _discoverable_abilities(self, turn: TurnContext) -> List[Dict[str, Any]]:
        """``{name, description, parameters}`` for each tool the agent may
        use: executor abilities from their signatures, extension abilities
        from their methods."""
        found: List[Dict[str, Any]] = []
        for tool in sorted(turn.allowed):
            schema = self._tool_schema(tool, turn)
            if schema is not None:
                function = schema["function"]
                found.append(
                    {
                        "name": function["name"],
                        "description": function["description"],
                        "parameters": function["parameters"],
                    }
                )
        return found

    def _tool_schema(self, tool: str, turn: TurnContext) -> Optional[Dict[str, Any]]:
        if not turn.invoker.is_allowed(tool, turn.allowed):
            return None
        performed = turn.self_ability(tool)
        if performed is not None:
            return ability_to_tool_schema(tool, SELF_ABILITY_SIGNATURES[performed])
        grant = turn.allowed[tool]
        method = turn.invoker.resolve(grant)
        if method is None or not turn.invoker.offers(grant, method):
            return None
        return ability_to_tool_schema(tool, method)

    def _remember_searched_abilities(
        self, turn: TurnContext, matches: List[Dict[str, Any]]
    ) -> None:
        """Merge newly discovered abilities into the reserved key, by name."""
        memory = self._short_term(turn.acting)
        stored = memory.as_dict(turn.agent.id).get(SEARCHED_ABILITIES_KEY)
        by_name: Dict[str, Dict[str, Any]] = {}
        if stored:
            for entry in json.loads(stored):
                by_name[entry["name"]] = entry
        for descriptor in matches:
            by_name[descriptor["name"]] = descriptor
        memory.remember(
            turn.agent.id,
            SEARCHED_ABILITIES_KEY,
            json.dumps(sorted(by_name.values(), key=lambda d: d["name"])),
        )

    def _build_tools(self, turn: TurnContext) -> Optional[List[Dict[str, Any]]]:
        """The model-facing tools: every granted tool that can run."""
        tools = [
            schema
            for schema in (
                self._tool_schema(tool, turn) for tool in sorted(turn.allowed)
            )
            if schema is not None
        ]
        return tools or None

    def _turn_prompts(self, agent: Any, instance: Any, acting: str) -> Tuple[str, str]:
        """The turn's system prompt and its user message.

        The system prompt is the agent's context prompts (else the default)
        with the turn's state in their {VARIABLE} placeholders, and the
        notice that fenced text is data. A placeholder whose value came
        from outside (UNTRUSTED_PLACEHOLDERS) is filled with where that
        value is instead: the user message, fenced as untrusted data, after
        the payload (or a plain request to take the turn)."""
        base = "\n\n".join(
            self._as(AgentContextPromptManager, acting).contents(agent.id)
        )
        invocation = self._invocation_context(instance, acting)
        recent = self._recent_activity(agent, acting)
        substitutions: Dict[str, Any] = {
            "CURRENT_TIME": datetime.now(timezone.utc).isoformat(),
            "INVOCATION_CONTEXT": invocation,
            "RECENT_ACTIVITY": recent,
            "AGENT_MEMORY": self._agent_memory(agent, acting),
            "ADDITIONAL_CONTEXT": instance.payload or "",
        }
        substitutions.update(
            self._sentience_substitutions(agent, instance, acting, invocation, recent)
        )
        template = base or DEFAULT_THINKING_TURN_PROMPT
        named = {
            match.group("double") or match.group("single")
            for match in PLACEHOLDER.finditer(template)
        }
        fenced: List[str] = []
        for key, name in UNTRUSTED_PLACEHOLDERS.items():
            value = str(substitutions.get(key, ""))
            substitutions[key] = f"[{name}: in the turn's message, as untrusted data]"
            if name == PAYLOAD or key not in named:
                continue
            if value.strip() not in NOTHING_TO_FENCE:
                fenced.append(untrusted(name, value))
        payload = instance.payload or ""
        fenced.append(untrusted(PAYLOAD, payload) if payload else NO_PAYLOAD)
        system = self._inject(template, substitutions)
        if instance.trigger_message_id:
            # After the template is filled: a style's braces are its own.
            style = self._as(ConversationAgentManager, acting).style_for(
                agent.id, instance.trigger_message_id
            )
            if style:
                system += "\n\n# How your answers sound\n" + "\n\n".join(style)
        return f"{system}\n\n{UNTRUSTED_NOTICE}", "\n\n".join(fenced)

    def _sentience_substitutions(
        self,
        agent: Any,
        instance: Any,
        acting: str,
        invocation: Optional[str] = None,
        recent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """The {{PLACEHOLDER}}s of the sentience-style prompt: timing,
        continuity and memory, from the agent's real turns. Each is a bounded
        query: a turn's prompt costs the same however many turns came
        before it. ``invocation`` and ``recent`` are passed in when the
        caller has already worked them out, else worked out here."""
        if invocation is None:
            invocation = self._invocation_context(instance, acting)
        if recent is None:
            recent = self._recent_activity(agent, acting)
        turns = self._as(InvocationInstanceManager, acting)
        prior = self._turn_before(turns, agent.id, instance)
        previous_thought = ""
        if prior is not None:
            roots = self._as(ActivityManager, acting).list(
                invocation_instance_id=prior.id, parent_id=None, limit=1
            )
            previous_thought = roots[0].body if roots else ""
        short_term = self._short_term(acting).as_dict(agent.id)
        visible_memory = {
            key: value
            for key, value in short_term.items()
            if not key.startswith(RESERVED_MEMORY_PREFIX)
        }
        return {
            "ITERATIONS": turns.count(agent_id=agent.id),
            "TIMEZONE": "UTC",
            "START_TIME": datetime.now(timezone.utc).isoformat(),
            "PREVIOUS_START_TIME": (prior.started_at if prior else None) or "",
            "PREVIOUS_END_TIME": (prior.completed_at if prior else None) or "",
            "MAXIMUM_CONTEXT_SIZE": "unknown",
            "CURRENT_CONTEXT_SIZE": "unknown",
            "IN_CONTEXT_ABILITIES": short_term.get(SEARCHED_ABILITIES_KEY, "[]"),
            "SHORT_TERM_MEMORIES": json.dumps(visible_memory),
            "SENSORY_INPUTS": json.dumps(
                {"invocation": invocation, "message": instance.payload or ""}
            ),
            "ABILITY_RESULTS": "[]",
            "PREVIOUS_THOUGHT": previous_thought,
            "PREVIOUS_THOUGHTS": recent,
        }

    @staticmethod
    def _turn_before(turns: Any, agent_id: str, instance: Any) -> Any:
        """The agent's turn made last before ``instance``, or None."""
        if instance.created_at is None:
            return None
        found = turns.list(
            agent_id=agent_id,
            filters=[turns.DB.created_at < instance.created_at],
            sort_by="created_at",
            sort_order="desc",
            limit=1,
        )
        return found[0] if found else None

    def _in_band_tool_instructions(self, turn: TurnContext) -> str:
        """For in-band mode: how to call a tool, and which may be called."""
        callable_tools = sorted(
            tool for tool in turn.allowed if turn.invoker.is_allowed(tool, turn.allowed)
        )
        listed = ", ".join(callable_tools) if callable_tools else "(none)"
        return (
            "\n\n# Tool Call Format\n"
            "To use an ability, emit one or more fenced code blocks with the "
            "language `tool`, each containing a JSON object of the form "
            '{"ability": "<name>", "args": { ... }}. Text outside these blocks '
            "is internal monologue and is NOT visible to anyone unless you use "
            f"the speak ability. Abilities callable this cycle: {listed}.\n"
            "Example:\n"
            "```tool\n"
            '{"ability": "speak", "args": {"to": "James", "body": "Hello."}}\n'
            "```"
        )

    @staticmethod
    def _parse_in_band_calls(text: Optional[str]) -> List[ToolCall]:
        """```tool fenced JSON blocks as ``(id, name, args)`` calls, from
        ``{"ability"|"tool": name, "args": {...}}`` or ``{name: {...}}``."""
        calls: List[ToolCall] = []
        for match in IN_BAND_CALL.finditer(text or ""):
            try:
                block = json.loads(match.group(1).strip())
            except json.JSONDecodeError:
                continue
            if not isinstance(block, dict):
                continue
            name = block.get("ability") or block.get("tool")
            args: Any = block.get("args") or {}
            if not name and len(block) == 1:
                name, value = next(iter(block.items()))
                args = value.get("args", value) if isinstance(value, dict) else {}
            if name and isinstance(args, dict):
                calls.append((None, name, args))
        return calls

    @staticmethod
    def _strip_tool_blocks(text: str) -> str:
        """The monologue without its ```tool blocks."""
        return IN_BAND_CALL.sub("", text).strip()

    def _invocation_context(self, instance: Any, acting: str) -> str:
        if instance.trigger_message_id:
            return f"a conversation message ({instance.trigger_message_id})"
        if instance.invocation_trigger_id:
            trigger = self._as(InvocationTriggerManager, acting).get(
                id=instance.invocation_trigger_id
            )
            due = f", due {trigger.due_at.isoformat()}" if trigger.due_at else ""
            return (
                f"a configured {trigger.invocation_type} trigger ({trigger.id}, "
                f"priority {trigger.priority}{due})"
            )
        return "an ad-hoc invocation"

    def _recent_activity(self, agent: Any, acting: str) -> str:
        """The outcomes of the agent's last few turns."""
        recent = self._as(InvocationInstanceManager, acting).list(
            agent_id=agent.id,
            sort_by="created_at",
            sort_order="desc",
            limit=RECENT_TURNS,
        )
        if not recent:
            return "none yet"
        return "; ".join(f"{turn.status} turn" for turn in recent)

    def _agent_memory(self, agent: Any, acting: str) -> str:
        """The agent's most recent long-term memories (``recall`` searches
        the rest)."""
        memories = self._long_term(acting).recent(agent.id, PROMPT_MEMORY_LIMIT)
        return "\n".join(f"- {m.content}" for m in memories if m.content) or "none"

    def _make_rotation_chat(self, agent: Any, acting: str) -> ChatTransport:
        """Native chat, failing over across model instances: the agent's
        pinned provider instances when it has any, else its rotation.
        Tokens used are recorded against the agent's owner."""

        async def chat(
            messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]]
        ) -> Dict[str, Any]:
            from zephyrex.extensions.ai.EXT_AI import CHAT, EXT_AI

            rotation = await call_off_loop(self._thinking_rotation, agent, acting, CHAT)
            answer: Dict[str, Any] = await rotation.arotate(
                EXT_AI.provider_call(CHAT),
                messages,
                tools,
                requester_id=acting,
                ability=CHAT,
            )
            return answer

        return chat

    def _thinking_rotation(self, agent: Any, acting: str, ability: str) -> Any:
        """What the agent thinks over for ``ability``: its usable pinned
        instances, overriding its rotation, or (pinned to none) its
        rotation, without the instances switched off for the agent. A pinned
        agent none of whose instances is usable, or an agent with neither,
        cannot think: a permanent error."""
        pinned, off = self._as(ProviderInstanceAgentManager, acting).pinned_and_off(
            agent.id
        )
        if pinned:
            usable = self._usable_pinned(agent, acting, pinned, ability)
            if not usable:
                raise PermanentExternalError(
                    f"none of the agent's {len(pinned)} pinned provider instances "
                    f"can be used for {ability}: each is disabled, deleted, no "
                    "longer visible to its owner, not allowed that ability, or "
                    "does not offer it"
                )
            return PinnedInstanceRotation(
                model_registry=self.model_registry,
                requester_id=acting,
                agent_id=agent.id,
                instance_ids=usable,
            )
        if not agent.rotation_id:
            raise PermanentExternalError("the agent has no rotation configured")
        if off:
            return RotationWithoutInstances(
                model_registry=self.model_registry,
                requester_id=acting,
                rotation_id=agent.rotation_id,
                off=off,
            )
        return RotationManager(
            requester_id=acting,
            target_id=agent.rotation_id,
            model_registry=self.model_registry,
        )

    def _usable_pinned(
        self, agent: Any, acting: str, pinned: List[str], ability: str
    ) -> List[str]:
        """The pinned instances (in order) a turn may think on now: still
        visible to the agent's owner (so not deleted), enabled, allowed the
        ability by the agent's restrictions, and of a provider offering it."""
        from zephyrex.extensions.ai.EXT_AI import EXT_AI

        restricted = self._as(ProviderInstanceAgentAbilityManager, acting).allowed(
            agent.id
        )
        ability_ids = catalog_ability_ids(self.model_registry, EXT_AI.name, ability)
        # The shared rule (visible to the owner, live, enabled, of a provider
        # offering the ability), with the agent's own restrictions on top.
        return [
            instance.id
            for _, instance in usable_instances(
                self.model_registry, acting, pinned, capability=ability
            )
            if instance.id not in restricted or restricted[instance.id] & ability_ids
        ]

    def _speakable_conversations(self, turn: TurnContext) -> Dict[str, None]:
        """The conversations the agent may speak into, in order: the
        triggering message's, then each it actively takes part in."""
        from zephyrex.extensions.conversations.BLL_Conversations import MessageManager

        found: Dict[str, None] = {}
        if turn.instance.trigger_message_id:
            try:
                message = self._as(MessageManager, turn.acting).get(
                    id=turn.instance.trigger_message_id
                )
                found[str(message.conversation_id)] = None
            except HTTPException as error:
                if error.status_code != 404:
                    raise
        for seat in self._as(ConversationAgentManager, turn.acting).list(
            agent_id=turn.agent.id, active=True
        ):
            found.setdefault(str(seat.conversation_id), None)
        return found

    @staticmethod
    def _assistant_message_dict(message: Mapping[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {"role": "assistant", "content": message.get("content")}
        if message.get("tool_calls"):
            out["tool_calls"] = message["tool_calls"]
        return out

    @staticmethod
    def _stringify(value: Any) -> str:
        if isinstance(value, str):
            return value
        return json.dumps(value, default=str)

    @staticmethod
    def _inject(template: str, substitutions: Mapping[str, Any]) -> str:
        """Fill ``{KEY}`` and ``{{KEY}}`` and drop unfilled ``{{KEY}}``s, so
        a raw template never reaches the model. Other braces (JSON in the
        prompt) are left alone.

        One pass over the template: a substituted value is never rescanned,
        so a placeholder inside one (the user's payload) stays literal text
        instead of expanding to another key's value."""

        def replace(match: re.Match[str]) -> str:
            key = match.group("double") or match.group("single")
            if key in substitutions:
                return str(substitutions[key])
            return "" if match.group("double") else match.group(0)

        return PLACEHOLDER.sub(replace, template)


_CUT_NOTE = re.compile(r"\n\[\d+ more characters cut\]\Z")


def bounded(text: str, limit: int = MAX_TOOL_RESULT_CHARACTERS) -> str:
    """``text``, cut to ``limit`` characters with a note of how many went.
    Text it already cut is returned as is, so bounding twice (the dispatch,
    then the turn's loop) keeps the first, true count."""
    if len(text) <= limit:
        return text
    note = _CUT_NOTE.search(text)
    if note is not None and note.start() <= limit:
        return text
    return f"{text[:limit]}\n[{len(text) - limit} more characters cut]"


def _speak_signature(message: str, conversation_id: str = "") -> None:
    """Send a message to the operator/conversation. Use only when you have
    something worth their attention.

    Args:
        message: What to say to the operator.
        conversation_id: Optional conversation to speak into; defaults to the
            turn's conversation.
    """


def _memorize_signature(body: str, key: str = "", long: bool = False) -> None:
    """Save a memory. Short-term (default) is keyed working memory; set long=true
    to store it durably in long-term memory.

    Args:
        body: The content to remember.
        key: Short-term memory key (required unless long); re-using a key
            overwrites it.
        long: Store in long-term memory instead of short-term working memory.
    """


def _trim_signature(memories: List[str]) -> None:
    """Remove entries from short-term working memory by key.

    Args:
        memories: The short-term memory keys to drop.
    """


def _recall_signature(search: str = "") -> None:
    """Search long-term memory for entries relevant to a query.

    Args:
        search: What to look for; empty returns the most recent memories.
    """


def _abilities_signature(search: str = "") -> None:
    """Discover the abilities available to you. Returns each ability's name,
    purpose, and parameters so you can call it.

    Args:
        search: Optional term to filter abilities by name or purpose; empty
            returns everything you are entitled to use.
    """


# The executor abilities' tool schemas come from these signatures; they are
# never called.
SELF_ABILITY_SIGNATURES: Dict[str, Callable[..., Any]] = {
    SPEAK_ABILITY: _speak_signature,
    MEMORIZE_ABILITY: _memorize_signature,
    TRIM_ABILITY: _trim_signature,
    RECALL_ABILITY: _recall_signature,
    ABILITIES_ABILITY: _abilities_signature,
}


def ensure_ability(
    model_registry: Any, name: str, extension: str = EXTENSION_NAME
) -> str:
    """The id of ``extension``'s Ability row called ``name``, made (with
    the extension's row) if the registry was never seeded with it.

    A turn's root activity is typed by ``thinking_turn``, so the row must
    exist even where seeding has not run. Abilities and extensions are
    system records: SYSTEM writes them, as seeding does, so every user may
    read them (a ROOT-made row is ROOT's alone)."""
    system = env("SYSTEM_ID")
    extensions = ExtensionManager(requester_id=system, model_registry=model_registry)
    abilities = AbilityManager(requester_id=system, model_registry=model_registry)
    found = extensions.list(name=extension)
    extension_id = found[0].id if found else extensions.create(name=extension).id
    existing = abilities.list(name=name, extension_id=extension_id)
    if existing:
        return str(existing[0].id)
    return str(abilities.create(name=name, extension_id=extension_id, meta=True).id)


def catalog_ability_ids(model_registry: Any, extension: str, name: str) -> Set[str]:
    """The ids of ``extension``'s Ability rows called ``name`` (none where
    it was never seeded)."""
    system = env("SYSTEM_ID")
    found = ExtensionManager(requester_id=system, model_registry=model_registry).list(
        name=extension
    )
    if not found:
        return set()
    return {
        str(row.id)
        for row in AbilityManager(
            requester_id=system, model_registry=model_registry
        ).list(name=name, extension_id=found[0].id)
    }


@dataclass(frozen=True)
class PinnedLink:
    """One step of a :class:`PinnedInstanceRotation`, shaped as the rows a
    rotation walks."""

    id: str
    provider_instance_id: str
    parent_id: Optional[str] = None


class PinnedInstanceRotation(RotationManager):
    """A rotation over the provider instances an agent is pinned to, in
    order, instead of a stored rotation's: the framework's retry, failover
    and typed-error policy, applied to them. Each is read as the agent's
    owner when tried."""

    def __init__(
        self,
        model_registry: Any,
        requester_id: str,
        agent_id: str,
        instance_ids: List[str],
    ) -> None:
        super().__init__(
            model_registry=model_registry,
            requester_id=requester_id,
            target_id=f"pinned instances of agent {agent_id}",
        )
        self._links = [
            PinnedLink(id=f"{agent_id}:{instance_id}", provider_instance_id=instance_id)
            for instance_id in instance_ids
        ]

    def _get_ordered_rotation_provider_instances(self) -> List[PinnedLink]:
        return list(self._links)


class RotationWithoutInstances(RotationManager):
    """A stored rotation, in its order, without the provider instances
    switched off for the agent that thinks on it."""

    def __init__(
        self, model_registry: Any, requester_id: str, rotation_id: str, off: Set[str]
    ) -> None:
        super().__init__(
            model_registry=model_registry,
            requester_id=requester_id,
            target_id=rotation_id,
        )
        self._off = off

    def _get_ordered_rotation_provider_instances(self) -> List[Any]:
        kept = [
            link
            for link in super()._get_ordered_rotation_provider_instances()
            if link.provider_instance_id not in self._off
        ]
        if not kept:
            raise PermanentExternalError(
                "every provider instance of the agent's rotation is switched "
                "off for the agent"
            )
        return kept


async def fire_turn(
    model_registry: Any,
    agent_id: str,
    payload: Optional[str],
    *,
    trigger_id: Optional[str] = None,
    trigger_message_id: Optional[str] = None,
    reply_branch_id: Optional[str] = None,
    executor: Optional[AgentTurnExecutor] = None,
) -> Any:
    """One turn of the agent, its owner's: made as them, run, and returned
    finished (succeeded or failed). HTTPException when the turn cannot be
    made (the agent is gone, or its owner may no longer run it)."""
    owner, instances, instance = await call_off_loop(
        _made_turn,
        model_registry,
        agent_id,
        payload,
        trigger_id,
        trigger_message_id,
        reply_branch_id,
    )
    runner = executor or AgentTurnExecutor(
        model_registry=model_registry, requester_id=owner
    )
    await runner.run(instance.id)
    return await call_off_loop(instances.get, id=instance.id)


def _made_turn(
    model_registry: Any,
    agent_id: str,
    payload: Optional[str],
    trigger_id: Optional[str],
    trigger_message_id: Optional[str],
    reply_branch_id: Optional[str] = None,
) -> Tuple[str, Any, Any]:
    """The turn's owner, their instance manager, and the instance made."""
    root = env("ROOT_ID")
    # A deleted agent is gone (404), even to the monitor, which acts as ROOT.
    agent = AgentManager.trusted(model_registry).get(id=agent_id)
    owner = agent.user_id or root
    instances = InvocationInstanceManager(
        requester_id=owner, model_registry=model_registry
    )
    instance = instances.create_trusted(
        agent_id=agent.id,
        invocation_trigger_id=trigger_id,
        trigger_message_id=trigger_message_id,
        reply_branch_id=reply_branch_id,
        payload=payload,
    )
    return owner, instances, instance

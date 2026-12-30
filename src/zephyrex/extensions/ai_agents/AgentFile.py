# SPDX-License-Identifier: AGPL-3.0-or-later
"""An agent copied: to another agent (:func:`clone`), to a file
(:func:`save`), and from a file to a new agent (:func:`load`).

All three act as the requester, and take along only what the requester may
read: a context prompt, rotation or provider instance they can't see is left
out, and counted, never named. Each says what it left out.

A clone or a loaded agent is the requester's own, in no team. A clone uses
the same context prompts, rotation and provider instances as the original; a
loaded one gets prompts of its own, made from the file's texts. A clone gets
the tools the requester may grant. A loaded agent gets none: a file is only
what someone says an agent was, so the tools it names are listed for its new
owner to grant. Never copied: :data:`NEVER_COPIED`.

An agent pinned to provider instances thinks on nothing else, and one can be
kept off an instance or have its use limited. Where none of its pins, or not
every such restriction, can come along, its clone gets no rotation either: it
would send what it is told to models the original never used.

The file is :class:`AgentFile` as JSON. It holds no ids, keys or addresses.
``format`` and ``version`` say what it is; a change an older reader would get
wrong raises ``version``. A field it doesn't know is refused."""

from datetime import datetime
from typing import Any, Dict, Iterable, List, Literal, Optional, Set, Tuple

from fastapi import HTTPException
from pydantic import BaseModel as RouteModel
from pydantic import ConfigDict, Field, model_validator

from zephyrex.database.AbstractDatabaseEntity import live_reads
from zephyrex.extensions.ai_prompts.BLL_AI_Prompts import (
    MAX_PROMPT_CHARACTERS,
    PromptManager,
)
from zephyrex.lib.DateTimeUtils import utc_now

FORMAT = "zephyrex.agent"
MAX_NAME = 200
MAX_FILE_PROMPTS = 100
MAX_FILE_TOOLS = 1000
# All the prompts' text together: it goes into every turn of the agent.
MAX_FILE_CHARACTERS = 5 * MAX_PROMPT_CHARACTERS

# What neither a clone nor a file ever has. Memories can hold what someone
# told the agent in private, and a copied trigger would fire twice.
NEVER_COPIED = (
    "memories",
    "triggers",
    "conversations",
    "turns",
    "accounts",
    "keys",
    "team",
    "labels",
    "favourite",
)
# Nor has a file these: its reader could not use the instances, and an
# address in it would have their browser call a server of the writer's.
NEVER_IN_A_FILE = (*NEVER_COPIED, "provider_instances", "image")


class FilePart(RouteModel):
    model_config = ConfigDict(extra="forbid")


class AgentTool(FilePart):
    """An ability, by the names its extension gives it."""

    extension: str = Field(..., min_length=1, max_length=MAX_NAME)
    name: str = Field(..., min_length=1, max_length=MAX_NAME)


class FilePrompt(FilePart):
    name: str = Field(..., min_length=1, max_length=MAX_NAME)
    description: Optional[str] = None
    content: str = Field(..., max_length=MAX_PROMPT_CHARACTERS)


class FileAgent(FilePart):
    name: str = Field(..., min_length=1, max_length=MAX_NAME)
    keeps_tags: bool = False
    rotation: Optional[str] = Field(
        None,
        max_length=MAX_NAME,
        description="The name of the rotation it thought with; a loaded agent "
        "has none until its owner picks one",
    )


class AgentFile(FilePart):
    format: Literal["zephyrex.agent"]
    version: Literal[1]
    exported_at: Optional[datetime] = None
    agent: FileAgent
    context_prompts: List[FilePrompt] = Field(
        default_factory=list, description="In the order the agent reads them"
    )
    context_prompts_left_out: int = Field(
        0,
        ge=0,
        le=1_000_000,
        description="How many more it had, which whoever saved it couldn't see",
    )
    tools: List[AgentTool] = Field(
        default_factory=list,
        description="The tools it could use. Loading grants none of them",
    )

    @model_validator(mode="after")
    def _fits(self) -> "AgentFile":
        problem = too_large(self.context_prompts, self.tools)
        if problem:
            raise ValueError(problem)
        return self


class LeftOut(RouteModel):
    """What a new agent doesn't have of the one it was made from."""

    tools: List[AgentTool] = Field(
        description="Of a clone: those only an administrator may grant. Of a "
        "loaded agent: all the file names"
    )
    tools_gone: int = Field(
        description="Of a clone: how many it had that no longer exist"
    )
    context_prompts: int = Field(description="How many whoever copied it couldn't see")
    provider_instances: int = Field(
        description="How many provider instances the requester can't use"
    )
    rotation: bool = Field(description="It had a rotation; the new one has none")
    never_copied: List[str] = Field(description="What is never copied")


def too_large(prompts: List[FilePrompt], tools: List[AgentTool]) -> Optional[str]:
    """Why these don't fit in a file, or None."""
    if len(prompts) > MAX_FILE_PROMPTS:
        return f"An agent's file has at most {MAX_FILE_PROMPTS} context prompts"
    if len(tools) > MAX_FILE_TOOLS:
        return f"An agent's file has at most {MAX_FILE_TOOLS} tools"
    size = sum(len(p.content) + len(p.description or "") for p in prompts)
    if size > MAX_FILE_CHARACTERS:
        return (
            f"An agent's file has at most {MAX_FILE_CHARACTERS} characters of "
            "context prompts"
        )
    return None


def clone(agents: Any, agent_id: str) -> Tuple[Any, LeftOut]:
    """A new agent of the requester's, set up as ``agent_id`` is: all of it
    or, on an error, nothing."""
    from zephyrex.extensions.ai_agents import BLL_AI_Agents as bll

    grants = bll._as(bll.AgentAbilityManager, agents)
    links = bll._as(bll.AgentContextPromptManager, agents)
    instances = bll._as(bll.ProviderInstanceAgentManager, agents)
    uses = bll._as(bll.ProviderInstanceAgentAbilityManager, agents)
    with live_reads():
        source = bll._visible(agents, agent_id, "Agent not found")
        linked = _in_order(links, agent_id)
        prompts = _seen(
            bll._as(PromptManager, agents), (link.prompt_id for link in linked)
        )
        pins = _in_order(instances, agent_id)
        limits = uses.list(agent_id=agent_id)
        linked_ids = {str(row.provider_instance_id) for row in [*pins, *limits]}
        usable = _usable_instances(agents, linked_ids, limits)
        rotation_id = _rotation_id(agents, source, pins, linked_ids, usable)
        granted = _in_order(grants, agent_id)
        held = grants.performed(granted)
    allowed, refused = [], []
    for link, grant in held:
        if grants.may_grant(grant.extension, grant.name):
            allowed.append(link)
        else:
            refused.append(grant)
    with agents.model_registry.database_manager.unit_of_work():
        with agents.trusted_fields("imported"):
            made = agents.create(
                name=f"{source.name} (copy)",
                image_url=source.image_url,
                keeps_tags=source.keeps_tags,
                rotation_id=rotation_id,
                imported=source.imported,
            )
        links.create(
            entities=[
                {"agent_id": made.id, "prompt_id": link.prompt_id}
                for link in linked
                if str(link.prompt_id) in prompts
            ]
        )
        instances.create(
            entities=[
                {
                    "agent_id": made.id,
                    "provider_instance_id": pin.provider_instance_id,
                    "enabled": pin.enabled,
                }
                for pin in pins
                if str(pin.provider_instance_id) in usable
            ]
        )
        uses.create(
            entities=[
                {
                    "agent_id": made.id,
                    "provider_instance_id": limit.provider_instance_id,
                    "ability_id": limit.ability_id,
                    "state": limit.state,
                }
                for limit in limits
                if str(limit.provider_instance_id) in usable
            ]
        )
        grants.create(
            entities=[
                {
                    "agent_id": made.id,
                    "ability_id": link.ability_id,
                    "enabled": link.enabled,
                }
                for link in allowed
            ]
        )
    return made, LeftOut(
        tools=[_tool(grant) for grant in refused],
        tools_gone=len(granted) - len(held),
        context_prompts=sum(str(link.prompt_id) not in prompts for link in linked),
        provider_instances=len(linked_ids - usable),
        rotation=bool(source.rotation_id) and rotation_id is None,
        never_copied=list(NEVER_COPIED),
    )


def save(agents: Any, agent_id: str) -> AgentFile:
    """The agent as a file, for anyone who can see it."""
    from zephyrex.extensions.ai_agents import BLL_AI_Agents as bll

    grants = bll._as(bll.AgentAbilityManager, agents)
    with live_reads():
        source = bll._visible(agents, agent_id, "Agent not found")
        linked = _in_order(bll._as(bll.AgentContextPromptManager, agents), agent_id)
        seen = _seen(
            bll._as(PromptManager, agents), (link.prompt_id for link in linked)
        )
        rotation = _seen(
            bll._as(bll.RotationManager, agents), [source.rotation_id]
        ).get(str(source.rotation_id))
        tools = [_tool(grant) for grant in grants.grants(agent_id)]
    shown = [
        seen[str(link.prompt_id)] for link in linked if str(link.prompt_id) in seen
    ]
    prompts = [
        FilePrompt(
            name=(prompt.name or "Prompt")[:MAX_NAME],
            description=prompt.description,
            content=prompt.content or "",
        )
        for prompt in shown
    ]
    problem = too_large(prompts, tools)
    if problem:
        # Never a file that silently leaves some out.
        raise HTTPException(status_code=409, detail=problem)
    return AgentFile(
        format=FORMAT,
        version=1,
        exported_at=utc_now(),
        agent=FileAgent(
            name=(source.name or "Agent")[:MAX_NAME],
            keeps_tags=bool(source.keeps_tags),
            rotation=(rotation.name or "")[:MAX_NAME] or None if rotation else None,
        ),
        context_prompts=prompts,
        context_prompts_left_out=len(linked) - len(shown),
        tools=tools,
    )


def load(agents: Any, file: AgentFile) -> Tuple[Any, LeftOut]:
    """A new agent of the requester's from ``file``, with no tools: all of
    it or, on an error, nothing."""
    from zephyrex.extensions.ai_agents import BLL_AI_Agents as bll

    links = bll._as(bll.AgentContextPromptManager, agents)
    prompts = bll._as(PromptManager, agents)
    with agents.model_registry.database_manager.unit_of_work():
        with agents.trusted_fields("imported"):
            made = agents.create(
                name=file.agent.name,
                keeps_tags=file.agent.keeps_tags,
                imported=True,
            )
        texts = prompts.create(
            entities=[
                {
                    "name": prompt.name,
                    "description": prompt.description,
                    "content": prompt.content,
                }
                for prompt in file.context_prompts
            ]
        )
        links.create(
            entities=[{"agent_id": made.id, "prompt_id": text.id} for text in texts]
        )
    return made, LeftOut(
        tools=file.tools,
        tools_gone=0,
        context_prompts=file.context_prompts_left_out,
        provider_instances=0,
        rotation=file.agent.rotation is not None,
        never_copied=list(NEVER_IN_A_FILE),
    )


def _in_order(manager: Any, agent_id: str) -> List[Any]:
    """The agent's rows of ``manager``'s, in the order they were made."""
    found: List[Any] = manager.list(
        agent_id=agent_id, sort_by="created_at", sort_order="asc"
    )
    return found


def _seen(manager: Any, ids: Iterable[Optional[str]]) -> Dict[str, Any]:
    """Those of ``ids`` that ``manager``'s requester can see, by id."""
    wanted = {str(record_id) for record_id in ids if record_id}
    if not wanted:
        return {}
    rows = manager.list(filters=[manager.DB.id.in_(wanted)])
    return {str(row.id): row for row in rows}


def _usable_instances(agents: Any, linked: Set[str], limits: List[Any]) -> Set[str]:
    """Those of the ``linked`` instances a clone may have: those the requester
    sees, less any limited to an ability that is gone, whose limit could not
    be copied and which would then be open to any use."""
    from zephyrex.extensions.ai_agents import BLL_AI_Agents as bll

    instances = bll._as(bll.ProviderInstanceManager, agents)
    seen = set(_seen(instances, linked))
    abilities = _seen(
        bll._catalog(bll.AbilityManager, agents), (limit.ability_id for limit in limits)
    )
    return seen - {
        str(limit.provider_instance_id)
        for limit in limits
        if str(limit.ability_id) not in abilities
    }


def _rotation_id(
    agents: Any, source: Any, pins: List[Any], linked: Set[str], usable: Set[str]
) -> Optional[str]:
    """The rotation a clone gets: the original's, where the requester sees
    it and what kept the original off it, or off part of it, came along."""
    from zephyrex.extensions.ai_agents import BLL_AI_Agents as bll

    off = {str(pin.provider_instance_id) for pin in pins if not pin.enabled}
    pinned = {str(pin.provider_instance_id) for pin in pins} - off
    # While any pin holds, the rotation isn't thought with at all.
    kept_off = pinned & usable if pinned else linked <= usable
    if not kept_off:
        return None
    seen = _seen(bll._as(bll.RotationManager, agents), [source.rotation_id])
    return next(iter(seen), None)


def _tool(grant: Any) -> AgentTool:
    return AgentTool(extension=grant.extension, name=grant.name)

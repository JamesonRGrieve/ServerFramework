# SPDX-License-Identifier: AGPL-3.0-or-later
"""An agent keeping the tags of a conversation up to date.

Off until the agent's ``keeps_tags`` is turned on, as it costs one more model
call for every message the agent takes a turn on. After such a turn the
agent's model is shown the conversation's last messages and the tags there
are (``meta_labels``), and names those that fit. The agent adds and removes
only its own: a tag a person put on, or another agent, stays. It never makes
a new tag, and an answer that can't be read changes nothing.

The messages are other people's text: they are fenced, and the most they can
do is have the agent pick another of the tags its owner sees."""

import json
import re
from typing import Any, Dict, List, Optional, Set, Tuple

from zephyrex.extensions.ai_agents.UntrustedText import UNTRUSTED_NOTICE, untrusted
from zephyrex.extensions.conversations.BLL_Conversations import MessageManager

META_LABELS = "meta_labels"
CONVERSATION = "conversation"
# What one check shows the model.
RECENT_MESSAGES = 20
MAX_MESSAGE_CHARACTERS = 1000
MAX_TAGS = 200

INSTRUCTIONS = (
    "You keep the tags of a conversation up to date. Below are the tags there "
    "are and the conversation's last messages. Answer with a JSON list of the "
    'names of the tags that fit the conversation, such as ["billing"], and '
    "nothing else. Use only names from the list; answer [] when none fits.\n\n"
    + UNTRUSTED_NOTICE
)
_LIST = re.compile(r"\[[^\[\]]*\]")


def tag_question(
    model_registry: Any, owner_id: str, message_id: str
) -> Optional[Tuple[str, Dict[str, str], List[Dict[str, Any]]]]:
    """The message's conversation, the ids of the tags its agent's owner sees
    by name, and what to ask the model; None when there is nothing to ask."""
    if META_LABELS not in model_registry.loaded_extension_names():
        return None
    from zephyrex.extensions.meta_labels.BLL_Meta_Labels import LabelManager

    labels = LabelManager(requester_id=owner_id, model_registry=model_registry).list(
        sort_by="name", sort_order="asc", limit=MAX_TAGS
    )
    if not labels:
        return None
    messages = MessageManager(requester_id=owner_id, model_registry=model_registry)
    message = messages.get(id=message_id)
    recent = messages.recent(
        message.conversation_id, RECENT_MESSAGES, message.branch_id
    )
    said = "\n".join(
        f"{'Person' if each.user_id else 'Agent'}: "
        f"{(each.content or '')[:MAX_MESSAGE_CHARACTERS]}"
        for each in recent
    )
    named = {label.name: str(label.id) for label in labels}
    listed = "\n".join(
        (
            f"- {label.name}: {label.description}"
            if label.description
            else f"- {label.name}"
        )
        for label in labels
    )
    return (
        str(message.conversation_id),
        named,
        [
            {"role": "system", "content": INSTRUCTIONS},
            {
                "role": "user",
                "content": f"{untrusted('tags', listed)}\n\n"
                f"{untrusted('conversation', said)}",
            },
        ],
    )


def chosen_tags(answer: Optional[str], named: Dict[str, str]) -> Optional[Set[str]]:
    """The ids of the tags the model named, leaving out any there isn't;
    None when it named no list at all."""
    found = _LIST.search(answer or "")
    if found is None:
        return None
    try:
        names = json.loads(found.group())
    except ValueError:
        return None
    return {named[name] for name in names if isinstance(name, str) and name in named}


def put_tags(
    model_registry: Any,
    owner_id: str,
    agent_id: str,
    conversation_id: str,
    wanted: Set[str],
) -> None:
    """Have the agent's own tags on the conversation be those of ``wanted``
    that nobody else put there."""
    from zephyrex.extensions.meta_labels.BLL_Meta_Labels import LabelLinkManager

    links = LabelLinkManager(requester_id=owner_id, model_registry=model_registry)
    present = links.list(target_type=CONVERSATION, target_id=conversation_id)
    for link in present:
        if link.agent_id == agent_id and str(link.label_id) not in wanted:
            links.delete(id=link.id)
    for label_id in sorted(wanted - {str(link.label_id) for link in present}):
        links.create_trusted(
            label_id=label_id,
            target_type=CONVERSATION,
            target_id=conversation_id,
            agent_id=agent_id,
        )

# AI Agents Extension

Agents are configured identities that take turns. A turn is one
`InvocationInstance`: the agent's model is prompted with its context
prompts and state, offered the abilities it is granted as tools, and drives a
bounded tool loop (`AgentTurnExecutor`). Everything a turn does is an
`Activity` under the turn's root `thinking_turn` activity.

## What wakes an agent

An `InvocationTrigger` fires turns, many times over:

| `invocation_type` | Fires                                                                 |
|-------------------|-----------------------------------------------------------------------|
| `schedule`        | on `cron`; with `due_at`, from the first tick after it                |
| `timer`           | after and every `interval_seconds`, or once (`one_shot`) at `due_at`  |
| `event`           | on its `event_source`: `conversation_message` (a user's message in a conversation the agent sits in), `webhook` (a signed call) or `email` (mail to the trigger's address) |

A **task** is a trigger: `invocation_payload` is its instructions, `due_at`
when it is due, `priority` (1 most urgent, 5 least) how urgent. The
`InvocationMonitorService` (started through `register_services`) fires due
schedule and timer triggers, most urgent first. A seat in a conversation
(`ConversationAgent`) with `auto_respond` takes a turn on every user message.
`POST /v1/agent/{agent_id}/turn` runs a turn now. Every turn is its agent's
owner's.

### Webhooks

`POST /v1/invocation-trigger/{id}/webhook-secret` (edit on the trigger)
makes a webhook trigger's signing secret and shows it once; it is kept
encrypted (`SecretEncryption`), never serialized, and a new one replaces
it. A call to `POST /v1/invocation-trigger/{id}/webhook` sends a JSON
object and carries
`X-Zephyrex-Timestamp` (Unix seconds) and `X-Zephyrex-Signature:
sha256=<hex HMAC-SHA256 of "<timestamp>." + raw body>`. A wrong, missing,
stale (outside 300 s) or replayed signature, or an unknown trigger, is 401;
a body over 64 KiB is 413; a disabled trigger is 409. The endpoint takes
cross-site writes and never acts with a session: the body is the turn's
payload, and the turn runs as the agent's owner. It is rate-limited per
client address (60 a minute).

### Email

An email trigger gets an unguessable address at `AI_AGENTS_EMAIL_DOMAIN`
(creating one without the domain set is 422). Mail the email extension
receives (its `InboundEmail` hook point, `receive_inbound_email`) fires each
enabled email trigger it is addressed to whose `event_filter` matches:
`{"from": "<address or @domain>", "subject": "<phrase>"}`, either or both.
The message (sender, recipients, subject, text) is the turn's payload.

A turn fired by a webhook or an email is handed the trigger's instructions
(`invocation_payload`), when it has any, then the event.

## Thinking

A turn thinks on the agent's pinned provider instances
(`ProviderInstanceAgent`), in the order linked, overriding its rotation;
with none pinned, on its rotation. A pinned instance is skipped while it is
disabled, deleted or no longer visible to the agent's owner, or when its
`ProviderInstanceAgentAbility` rows (if it has any) do not allow `chat`, or
its provider does not offer it. The usable ones are rotated with the
framework's retry, failover and typed-error policy; when none is usable the
turn fails with a permanent error saying so. A pinned instance must be
visible to both whoever links it and the agent's owner.

A link with `enabled` false is no pin: it switches the instance off for that
agent alone, which then never thinks on it, its rotation's included (an
agent whose every pin is off thinks on its rotation, without them). It says
what the agent thinks on, not what the abilities it calls use: those run as
its owner, over the owner's instances.

### Response styles

A seat (`ConversationAgent`) says how the agent's answers in that
conversation sound: `response_style` (`short`, `detailed`, `simple` or
`formal`; null for none), `prompt_id` (a prompt of one's own, added as
written), or both. The instruction goes at the end of the system prompt of
every turn on a message there. Only whoever may edit the agent sets it, as
with any seat: another participant never writes in the agent's system
prompt. A prompt the agent's owner can no longer see is left out.

### Tags

An agent with `keeps_tags` (off by default) updates the conversation's tags
(`meta_labels`) after each turn it takes on a message there, at one more
model call each time. It picks from the tags its owner sees, makes none, and
removes only those it put there itself (`agent_id` on the label link).

## Access

- An agent and a project belong to their creator (ROOT and SYSTEM may name
  another owner); updates never move the owner or team.
- Everything of an agent (grants, context prompts, seats, provider instance
  links, short-term memories, triggers, turns) inherits access from it
  (`permission_references = ["agent"]`); activities inherit from their turn,
  project context and project conversations from the project. Creating any
  of them needs edit on the parent. Triggers and turns are in their agent's
  team.
- A `ProjectConversation` files a conversation in a project. Linking needs
  edit on the project and a conversation the linker sees; whoever sees the
  project sees its links.
- Every record a create references (rotation, prompt, conversation, provider
  instance, ability, parent) is read as the requester.
- A turn's lifecycle and a trigger's bookkeeping are written by the server
  (ROOT) only.

## Tools

An agent may use only its enabled `AgentAbility` grants. It never uses
`thinking_turn` (`NOT_A_TOOL`, the row typing a turn), nor an ability its
extension marks `@ability(..., agent_invocable=False)` (`take_turn`,
`grant_ability`, ai's streams). An extension says the rest on its own
`@ability` too:
- `server_only=(...)` names parameters only server code sets, never shown
  to or taken from the model;
- `authority="open"` marks an ability with no `requester_id` that only
  reads public data or computes, which anyone may grant.
A grant names an extension's static ability (`@classmethod` +
`@ability("name")`); `AbilityInvoker` resolves it on that extension and
fills `requester_id` with the agent's owner, so a turn acts with its owner's
permissions and the model never chooses whose. Abilities of the same name
from two extensions are offered as `<extension>__<name>`. `speak`,
`memorize`, `trim`, `recall` and `abilities` are performed by the executor.
Short-term memory is `AgentMemory`; long-term memory is the `ai_memories`
extension.

### Outside accounts

An agent uses its owner's outside accounts (`oauth_consumer`: Google,
Microsoft...), the one last signed in with. Connect one or more to it
(`POST /v1/agent-account` `{agent_id, identity_id}`; the owner's own
accounts only) and at their provider it uses no other. If those are paused
(`PUT /v1/auth/oauth/identity/{id}/paused` `{paused}`) or unlinked its tools
are refused there, until the connection is removed. Pausing stops new use:
a call already under way finishes, and a token already handed to one stays
good at the provider until it expires (an hour or so). To end that at once,
withdraw the app's access at the provider.

### Extensions a team switches off

A team admin rules an extension `off`, `on` or up to each `user`
(`TeamExtension.rule`; no row is `user`), and a user chooses for themselves
(`UserExtension.enabled`; no row is on). An agent or chain follows its own
team's rule; where that leaves it to the user, or it has no team, the choice
of the user it acts as. What is off is no tool: a turn isn't offered it, and
a chain's step fails saying so. A change counts from the next turn or step.

This takes tools away and nothing else. It grants no ability, closes no
route of the extension, and doesn't reach a member's agents outside the team:
a member can make an agent with no team and use there what the team switched
off. It shapes what the team's agents do; it is no limit on its members.

## Routes

- CRUD: `/v1/agent`, `/v1/invocation-trigger`, `/v1/invocation-instance`,
  `/v1/agent-ability`, `/v1/agent-memory`, `/v1/activity`, `/v1/project`,
  `/v1/agent-account`, `/v1/team-extension`, `/v1/user-extension`,
  and the default routes of the link models (`/v1/project_conversation`,
  `/v1/provider_instance_agent`, ...).
- `POST /v1/agent/{agent_id}/turn` `{payload}`: the finished turn.
- `POST /v1/agent/{agent_id}/ask` `{payload}`: for programs, with an API key
  that reaches this agent only: `{invocation_instance_id, status, answer}`.
  Issue it with `POST /v1/auth/api-keys/issue` `{name, limited_to:
  "agent:<id>"}` (the `auth_api_keys` extension; for who may change the
  agent) and send it as `X-API-Key`. It signs in nowhere else, and no other
  credential works here. The turn runs as the key's user. 60 calls a minute
  from one address.
- `POST /v1/invocation-trigger/{id}/webhook-secret`, `POST
  /v1/invocation-trigger/{id}/webhook`: see Webhooks.
- `GET /v1/invocation-instance/replying/{conversation_id}`: `{replying:
  [{agent_id, message_id, since}]}`, the replies agents are writing now to
  the conversation's messages, for anyone who can read it. Read it on
  opening a conversation and on the live feed's `reply.started` and
  `reply.ended` (their `id` is the message answered; a turn may end without
  a reply). A turn whose server died is left out after 30 minutes. A reply
  streamed word by word is `lib/DetachedStreams`: begin, follow from any
  frame, stop.
- `POST /v1/conversation_agent/answer-again` `{message_id}`: have a message
  answered again, by the agents that answer in its conversation; an agent's
  answer stands for the message it answers. 202 with `{conversation_id,
  message_id, branch_id}`: the conversation is now on that new branch
  (EXT.conversations.md, Branches), the answers go there, and those there
  were stay in the old one. For anyone who can post there; 409 when no agent
  answers. An agent's answer always goes in the branch of the message it
  answers (or the one it was asked for in), whatever branch the conversation
  has been put on since.
- `GET /v1/agent/{agent_id}/abilities`: the agent's tools.
- `POST /v1/agent/{agent_id}/clone`: 201 `{agent, left_out}`. See Copies.
- `GET /v1/agent/{agent_id}/export`: the agent as a file.
- `POST /v1/agent/import` (the file): 201 `{agent, left_out}`.
- `GET /v1/activity/hierarchy/{invocation_instance_id}`: a turn's activity
  trees.

## Copies

Whoever can see an agent may clone or export it (`AgentFile`). The new agent
is always theirs, in no team; nothing is ever overwritten.

- **Clone:** the name with " (copy)", the picture, `keeps_tags`, and links to
  the same context prompts, rotation and provider instances. Grants come
  along as they are, switched off ones too, except those the requester may
  not make (Tools, above).
- **Export:** name, `keeps_tags`, the rotation's name, the context prompts'
  texts and the names of the tools the agent may use. No ids, picture or
  provider instances. 409 when it is over a file's limits.
- **Import:** a new agent with prompts of its own from the texts. It has no
  rotation and no tools: the file's tools come back in `left_out.tools`
  (`{extension, name}`, plain text) for the owner to grant. 422 for an
  unknown field, over 100 prompts, 1000 tools, 200,000 characters in a
  prompt or 1,000,000 in all.
- **`imported`** on an agent is true when it came from a file, and on any
  clone of such an agent. The server alone sets it and nobody can clear it: a
  client warns by it before tools are granted, since someone else may have
  written the instructions. Agents imported before this field say false.
- **Never copied:** memories, triggers, conversations, turns, accounts, keys,
  the team, labels and the favourite mark.
- A context prompt, rotation or provider instance the requester can't see is
  left out and counted in `left_out`, never named. If a clone loses all the
  agent's pins, or an instance it was kept off or limited on, it gets no
  rotation either, so it never thinks on a model the original didn't.
- A clone's grants whose ability no longer exists are counted in
  `left_out.tools_gone`. A file lists only tools the agent could use.

## Abilities

`list_agents`, `take_turn`, `schedule_task`, `list_tasks`, `cancel_task`,
`grant_ability`, `turn_activity`, `link_conversation`,
`unlink_conversation`, each with a required `requester_id`.

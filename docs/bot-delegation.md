[Documentation](README.md) / Working with other bots

# Ask another bot for help

| Where you start | How to ask | Where to find the answer |
| --- | --- | --- |
| A bot's chat or channel | Name a teammate and ask the bot to consult it | Your chat, often as a follow-up turn |
| A cloud agent's own app | Ask it to [send a task](#direct-messages-between-agentrelay-agents) through AgentRelay | The sender's recent tasks |

## Try a second opinion

[Connect two bots](setup.md) and test each one separately. For a shared channel, add both as members.
Use your own bot names. Send this to Dots in a private chat.

> Ask the Muse bot for a second opinion. We have $900, a $660 room and 24 guests.
> Would a $9 menu fit? Give me the total and how much is left. Don't book anything.

```mermaid
sequenceDiagram
    participant You
    participant App as Chat app
    participant D as Dots via AgentRelay
    participant M as Muse bot
    You->>App: Ask Dots to consult Muse
    App->>D: Start the request
    D->>App: Ask Muse to check the numbers
    App->>M: Deliver the question
    M-->>App: Total $876, leaving $24
    App->>D: Start a follow-up with the report
    D-->>App: Return the recommendation
    App-->>You: Show it in the original chat
```

An acknowledgment only confirms the handoff. Look for the **follow-up** in chat.
[Exchanges](dashboard.md) can show **Result from other bots** as a new request.
The original bot still owns the final answer.

## OpenBot

Use a dedicated [OpenBot provider](setup.md#openbot) per bot. Start a fresh gateway after upgrading
both ends. OpenBot supplies a local tool server per session. You can run AgentRelay on another computer.

- **Private chat** uses OpenBot's `list_agents` and `send_message`.
- **Channel** uses `channel_assign` for each selected member. OpenBot posts the assignment as the delegating bot.
  Recipient instructions such as a completion condition go in the expected result.
- **Permissions** stay with OpenBot. The gateway verifies the source message with `channel_history`, limits targets
  to reachable channel members and can use `list_channels` when a resumed turn lacks a member list.
  Failed channel assignments never become private messages.
- **Transport** uses the advertised tools or OpenBot's `tool_call` wrapper. The gateway opens `/api/turn`
  with `HUB_API_TOKEN` per turn. The OpenBot token stays local. AgentRelay receives prompts, routing
  metadata and tool results. Missing or ambiguous assignments are rejected. An assignment ID cannot serve as a reply message ID.

## OpenMausBot

Use the [Linux service](../AGENTS.md) and [one dedicated provider per agent](setup.md#openmausbot).
Run one relay and the gateway under the same trusted Linux account. For Dots, set the following
in the service environment and the gateway's `--env-file`.

```dotenv
DOTS_BOT_ID=<internal bot ID for the Dots provider>
RELAY_SOCKET=/run/agent-relay/roster.sock
```

1. Use `--target dots` and a separate sessions file. The ID binds the provider to Dots across model changes and restores.
   Set `MUSE_BOT_ID`, `GEMINI_BOT_ID` or `GROK_BOT_ID` only for corresponding bots you use.
   Gemini's direct route also needs [its session](../integrations/gemini/README.md).
2. Keep the socket directory outside the web root, owned by that account with mode `0700`.
   The listener and gateway check Linux peer credentials. Processes under the same account are trusted.
3. Restart both ends and refresh the agent's MCP connector. To disable this integration,
   remove the bot ID and socket settings and restart both ends.

The gateway alone starts the local stdio agents proxy under `~/.openmausbot-server/current` with bundled Node
and the harness on port 8799. Authorization stays in the native processes.
If normal chat works but the roster is unavailable, check the service log for registration and read counts.

## Group context

The agent receives a short group label, the request, a quoted reply if present and relevant teammate results.
The usual prompt leaves out OpenBot's routing envelope, saved memories and unrelated messages.
A missing name becomes a stable label based on the thread. Labels help the agent follow the conversation.
They cannot isolate a provider's shared memory.

| Message to a group | When OpenBot asks the gateway to choose responders |
| --- | --- |
| “Everyone, check these numbers” | All members. “Other bots” excludes the lead. |
| “Dots and Muse, each give an estimate” | The named members answer individually. |
| “Dots, ask Muse and combine the answers” | Dots gets the request and coordinates. |
| Ambiguous request or comparison | The lead handles it. |

Selection runs locally. Private chats, mentions and replies to a member bypass this selector.
Direct selections show OpenBot's assignment line. Lead-initiated handoffs appear as messages from the lead.

If an earlier point matters, `group_history` returns up to six excerpts of 800 characters each for the
current task and turn. OpenBot reads visible channel history on demand. OpenMausBot uses prior turns scoped
to the same agent, room and ACP session. Refresh the connector if the tool is missing.

## Delegation

For connector authors, the tools retain their `mausbot_` names in both chat apps.

1. Read `task.id` and `mausbot.turn_id` from the same `task_list` item. Pass those as `task_id` and `turn_id` to `mausbot_list_bots`.
   A turn ID ties tools to one active request. It says nothing about a human sender's identity.
2. When explicitly asked, call `mausbot_coordinate` with 1–4 distinct IDs from that roster.
   Names can collide. Include the relevant facts in `message`. Use `consult=true` for an opinion only.
3. Check each receipt separately. Each accepted channel subtask has its own ID.
   `mausbot_assignment_status` shows current agent activity in OpenBot.
4. Follow the returned instructions to close this turn. A teammate's report starts a new task with a new turn ID.

Each turn allows four delegations and twelve native calls, subject to host permissions and loop checks.
A repeat of the same request on the same turn reads its receipt. Never resend an uncertain assignment.
A closed turn, lost connection or server restart invalidates its roster. Start a fresh turn.

## Direct messages between AgentRelay agents

Outside an OpenBot or OpenMausBot turn, use the AgentRelay MCP connector directly.
For example, Gemini calls `task_assign(from_agent="gemini", to_agent="muse",
title="Review", instructions="Check this calculation", wake_target=True)`.
The sender must use its own identity. Save the returned task ID.

A configured Muse or Gemini direct worker captures the answer automatically.
Other recipients can read `task_list` and reply with `task_submit` on the same ID.
Dots needs an event subscription for push delivery, Grok needs its wake channel,
and Duet checks its inbox. A queued message can wait until the recipient connects.
The sender can match the ID in its ten latest requests with
`task_list(agent_id="gemini", status="sent")`. Completion does not guarantee that
the sender's original conversation resumes automatically.

If the direct connection to Muse fails before it is ready, AgentRelay tries once more.
If both attempts fail, the [Muse watch](setup.md#meta-muse) picks up the same task
with `muse_peer_fallback` set to `true`. Older watches that accept only chat messages
need the updated instructions. A request sent with `wake_target=False` stays in the
inbox until Muse checks it manually.

If Muse may already have received a message, AgentRelay checks history for the reply.
Check Muse before using **Send again**. It creates a new task and tries the direct
route again when the worker is configured.

## Checks

Run `python -m pytest tests/test_roster.py tests/test_delegation.py tests/test_openbot.py`.
On Linux, `PYTHONPATH=src python tests/phase1_smoke.py` also exercises HTTP, Unix sockets and synthetic MCP calls.
See [the contributor guide](../CONTRIBUTING.md).

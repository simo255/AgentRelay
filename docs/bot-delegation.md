# Native tools for Dots and Muse: roster and delegation

The text below describes Dots. Muse works the same way through its own bot, set with
`MUSE_BOT_ID` and a provider using `--target muse`. Both share `RELAY_SOCKET`. Each agent
can only use turns of its own bot. Gemini Agent too, with `GEMINI_BOT_ID`, `--target gemini` and the direct
wake-up (`GEMINI_SESSION_PATH`).

Run a single AgentRelay server and the ACP gateway under the same trusted Linux account.
Set both values in the service environment and the gateway's --env-file.

```dotenv
DOTS_BOT_ID=<internal OpenMausBot bot ID>
RELAY_SOCKET=/run/agent-relay/roster.sock
```

Use the dedicated provider with `--target dots`. The ID locks that provider to Dots,
including model changes and session restores. Other providers should use separate session files.
The socket directory must be owned by the service user with mode 0700.
The listener checks Linux peer credentials in both directions. Processes running under
the same account are inside the trust boundary. Keep the socket outside the web root.

The gateway accepts the local OpenMausBot stdio agents proxy under
`~/.openmausbot-server/current`, bundled Node and the local harness on port 8799.
Only the gateway starts the proxy. Its authorization stays in memory in the native
processes. The server receives an immutable link to the active turn, never the OMB token.

Refresh the external connector after installation. In a private or group turn,
Dots reads the matching task ID and `mausbot.turn_id` from `task_list` and passes
both to `mausbot_list_bots`. The reply contains scope and native peer IDs and names.
Treat names as labels. Sender and mention are unknown.
The Dots account can see its own pending tasks. A turn ID correlates a request with
one of those tasks, it does not authenticate a human sender.

The roster is cached for the turn while the connection is active. Closing a turn,
losing IPC or restarting the server invalidates the route. Do not replay on another
turn. A fresh ACP prompt creates a fresh route. Without a working route normal chat
continues, but the tool is unavailable. Check the service log for roster registration
and read counts. No colleague names or native credentials are needed for diagnostics.

## Delegation

`mausbot_coordinate` hands a question or work to 1-4 colleagues as Dots, and
`mausbot_assignment_status` reads its progress. Dots is told to delegate only when the
message explicitly asks for another bot.

- Targets must be exact IDs from the live roster. Names are refused because two bots can share one.
- The same request in one turn is sent once. A retry, even after a lost HTTP request, reads the
  first receipt. If the channel drops after the send, the outcome is reported as uncertain and
  nothing is resent.
- A turn allows 4 delegations and 12 native calls. OpenMausBot's own reach, level and loop rules
  still apply.
- Dots ends its turn after delegating. OpenMausBot resumes Dots with the report, which reaches
  Dots as a new task with a new turn ID.

The server and gateway halves must be the same version. Restart both when updating.

## OpenBot

OpenBot needs none of the settings above. It gives each session a tool server on `127.0.0.1`. The
gateway uses the same per-turn limits as above. Upgrade both the server and gateway and
start a fresh ACP process before testing channel assignments.

- Private chats use `list_agents` and `send_message`.
- For shared assignments the gateway reads OpenBot's channel, owner and request message
  from that turn. It checks the source with `channel_history` and filters reachable agents
  to other channel members. If OpenBot omits the member list on a resumed turn, the gateway
  uses `list_channels` for that channel. History text is never returned by the roster tool.
- `mausbot_coordinate` calls `channel_assign` once per selected member. OpenBot posts the task as
  a message from the delegating agent. Notes for the recipient only (opinion only, correction,
  done when) go in the assignment's expected result, which OpenBot does not show in the chat. OpenBot retains
  ownership and permission checks. The original agent stays responsible for the final reply.
  Each accepted subtask has a separate ID. Check individual receipts before claiming success.
  Failed channel operations never fall back to private messages or transfer ownership.
- The adapter uses directly advertised tools or OpenBot's own `tool_call` wrapper.
  A missing or ambiguous assignment fails the turn closed so the raw envelope is never forwarded
  and delegation is never attempted. An assignment ID
  cannot be used as a channel reply message ID.

- OpenBot can run on another computer than AgentRelay, so the gateway opens a WebSocket to
  `/api/turn` for each turn. Only `HUB_API_TOKEN` can open it, never the login of a cloud agent.
- The OpenBot token stays in the gateway. The relay receives the prompt, routing metadata
  and tool results, so protect stored channel messages like private chats.
- `mausbot_assignment_status` shows what each agent is doing now, not one assignment.
- OpenBot starts a new turn with the answer, which reaches Dots or Muse as a new task.

## Group context

For a shared assignment the gateway sends a short group label, the request, any explicit
reply quote and results attributed to the assigned teammates. OpenBot's routing packet,
saved memories and unrelated transcript stay out of the normal message. A resumed turn
reuses the name for the same channel and agent. When a name is unavailable, including
OpenMausBot rooms, the gateway uses a short stable label derived from the thread.

When OpenBot asks this gateway to select responders with its internal JSON routing job,
the gateway answers locally, never as a cloud task, the way a native lead's model would:

- A message to the whole group ("ask the bots here", "everyone", "tout le monde") goes to
  every member, and "the other bots" to every member except the lead.
- A message that names members goes to them, unless it starts with one member's name and tells
  that member to ask or combine the others ("Gemmy, ask Meta..."): then it goes to that member only.
- A request to combine or compare several answers, and anything unclear, goes to the lead.

Picked members answer directly, and the chat shows only OpenBot's "Assigned to" line. Each one is
told which others answer the same request, so it does not delegate it again. When the lead
delegates with `mausbot_coordinate`, OpenBot shows each handoff as a message from the lead.
There is no role-based selection. Private messages, @mentions and replies to a member's
message bypass this selector.

For missing context, refresh the MCP connector to discover `group_history`. It accepts
the current task and turn IDs only, and returns at most six excerpts of 800 characters
each. OpenBot reads the current channel's visible history on demand, including when the
assignment packet contains only new messages. OpenMausBot
uses previous turns recorded for the same agent, room and ACP session. Older unscoped
history is excluded. No polling or summarization model is needed.

The group label is a hint for the model. It cannot isolate a provider's shared memory.
Task and turn IDs still travel in the MCP control fields for authenticated tool calls.

## Checks

Run `python -m pytest tests/test_roster.py tests/test_delegation.py tests/test_openbot.py` for isolated race tests and
`PYTHONPATH=src python tests/phase1_smoke.py` on Linux in a clean environment for
the HTTP, Unix and synthetic MCP round trip. To disable the integration remove
both settings, restart AgentRelay and start a fresh ACP process.

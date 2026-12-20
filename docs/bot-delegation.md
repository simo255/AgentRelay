# Native tools for ZouDot and Muse: roster and delegation

The text below describes ZouDot. Muse works the same way through its own bot, set with
`MUSE_BOT_ID` and a provider using `--target muse`. Both share `ZOUDOT_SOCKET`. Each agent
can only use turns of its own bot. Gemini Agent too, with `GEMINI_BOT_ID`, `--target gemini` and the direct
wake-up (`GEMINI_SESSION_PATH`).

Run a single AgentRelay server and the ACP gateway under the same trusted Linux account.
Set both values in the service environment and the gateway's --env-file.

```dotenv
ZOUDOT_BOT_ID=<internal OpenMausBot bot ID>
ZOUDOT_SOCKET=/run/agent-relay/roster.sock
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

`mausbot_coordinate` hands a question or work to 1-4 colleagues as ZouDot, and
`mausbot_assignment_status` reads its progress. Dots is told to delegate only when the
message explicitly asks for another bot.

- Targets must be exact IDs from the live roster. Names are refused because two bots can share one.
- The same request in one turn is sent once. A retry, even after a lost HTTP request, reads the
  first receipt. If the channel drops after the send, the outcome is reported as uncertain and
  nothing is resent.
- A turn allows 4 delegations and 12 native calls. OpenMausBot's own reach, level and loop rules
  still apply.
- Dots ends its turn after delegating. OpenMausBot resumes ZouDot with the report, which reaches
  Dots as a new task with a new turn ID.

The server and gateway halves must be the same version. Restart both when updating.

## OpenBot

OpenBot needs none of the settings above. It gives each session a tool server on `127.0.0.1`. The
gateway uses its `list_agents` and `send_message` tools, with the same limits as above.

- OpenBot can run on another computer than AgentRelay, so the gateway opens a WebSocket to
  `/api/turn` for each turn. Only `HUB_API_TOKEN` can open it, never the login of a cloud agent.
- The OpenBot token stays in the gateway. The server only receives agent IDs, names and status.
- `mausbot_assignment_status` shows what each agent is doing now, not one assignment.
- OpenBot starts a new turn with the answer, which reaches Dots or Muse as a new task.

## Checks

Run `python -m pytest tests/test_roster.py tests/test_delegation.py tests/test_openbot.py` for isolated race tests and
`PYTHONPATH=src python tests/phase1_smoke.py` on Linux in a clean environment for
the HTTP, Unix and synthetic MCP round trip. To disable the integration remove
both settings, restart AgentRelay and start a fresh ACP process.

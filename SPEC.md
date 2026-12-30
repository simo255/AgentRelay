[AgentRelay](README.md) / [Documentation](docs/README.md) / Architecture

# How AgentRelay delivers a message

A chat app starts a local ACP gateway. The gateway sends requests to a FastAPI server.
The server stores tasks, notifies agents and correlates replies. A cloud agent can also
use the MCP server directly without starting a gateway.

```mermaid
flowchart TB
    subgraph Local["Chat computer"]
        App["OpenBot or OpenMausBot"] <-->|"ACP on stdio"| Gateway["agentRelay-acp"]
    end
    subgraph Server["Relay server"]
        API["Task API"] <--> Router["AgentRouter"]
        Router <--> DB[("SQLite")]
        Router <--> MCP["MCP tools"]
        Router --> Bridge["Delivery bridges"]
        DB --> UI["Exchanges dashboard"]
    end
    Gateway <-->|"HTTP requests and waits"| API
    Bridge -->|"Wake or direct delivery"| Agent["Cloud agent"]
    Agent <-->|"MCP over HTTPS"| MCP
```

[Get started](docs/getting-started.md) · [Connector instructions](docs/setup.md) · [Settings](.env.example) · [Add an adapter](docs/add-an-app.md)

## Trace one request

For a Dots bot in OpenBot, with the event subscription already active, a request follows this path.

```mermaid
sequenceDiagram
    participant C as Chat app
    participant G as ACP gateway
    participant R as AgentRelay
    participant D as Dots
    C->>G: session/prompt
    G->>R: POST /api/tasks
    R-->>G: Task ID
    R-->>D: task.assigned
    G->>R: Wait for that ID
    D->>R: task_list
    opt Work takes time
        D->>R: task_progress
    end
    D->>R: task_submit for the same ID
    R-->>G: Result
    G-->>C: Answer in the original session
```

The wake signal and the gateway wait can overlap. A successful webhook confirms delivery of a signal.
To verify an exchange, follow the task ID to a result and check the originating chat.
For a direct Gemini or Muse turn the worker captures the agent's own answer.
For [teammate assignments](docs/bot-delegation.md) the report starts a follow-up turn.

## Where to look in the code

| Responsibility | Entry point |
| --- | --- |
| Create app, register bridges, resume work | [main.py](src/agentRelay/main.py) |
| Agent IDs, aliases and timeouts | [core/agents.py](src/agentRelay/core/agents.py) |
| App recognition and prompt handling | [core/apps.py](src/agentRelay/core/apps.py) · [acp/apps.py](src/agentRelay/acp/apps.py) |
| ACP sessions, commands, files and replies | [gateway.py](src/agentRelay/acp/gateway.py) · [sessions.py](src/agentRelay/acp/sessions.py) |
| Create, dispatch, wait, steer, submit and cancel | [routes_tasks.py](src/agentRelay/api/routes_tasks.py) · [router.py](src/agentRelay/core/router.py) |
| Inbox, push, webhooks and direct workers | [bridges](src/agentRelay/bridges/) |
| Connector authentication and events | [auth.py](src/agentRelay/auth.py) · [mcp_server](src/agentRelay/mcp_server/) |
| Exchange views, status and diagnosis | [monitor.py](src/agentRelay/ui/monitor.py) · [problems.py](src/agentRelay/ui/problems.py) |

## MCP tools

Use `/mcp` with an agent-bound OAuth login or configured agent token.
The gateway's admin bearer token has broader access. [Credential boundaries](SECURITY.md).

| Tool | Contract |
| --- | --- |
| `hub_status` | Agent status, last activity and pending counts |
| `task_assign` | Supply your own `from_agent`, recipient, title and instructions. Save the returned `task_id`. `wake_target` defaults to true. |
| `task_list` | `pending` includes queued, dispatched and in-progress requests. `sent` returns your ten most recent outgoing tasks. |
| `task_progress` | Update a long-running task with a short note. The request remains open. |
| `task_submit` | Return a result or failure for the same task ID under the recipient's identity. Follow `reply_required` when present. |
| `file_read` / `file_send` | Read a private inbound file or attach a file before submitting a reply. [File formats](docs/files.md) |
| `mausbot_list_bots` | Get exact reachable bot IDs for the current task and turn. |
| `mausbot_coordinate` / `mausbot_assignment_status` | Hand off work and check progress within the host's permissions. [Limits](docs/bot-delegation.md#delegation) |
| `group_history` | Retrieve bounded excerpts from the active group. [Scope](docs/bot-delegation.md#group-context) |

The MCP Events extension supports `events/list`, `events/subscribe` and `events/unsubscribe`.
Dots subscribes to `task.assigned`. The callback challenge and deliveries use Standard Webhooks signatures.
See [the deployment playbook](AGENTS.md) for discovery, redirect and subscription compatibility checks.

## Storage and recovery

The [models](src/agentRelay/db/models.py) and [repository](src/agentRelay/db/repository.py)
define the current SQLite schema. The dashboard derives user-facing states from these records.

| Data | Purpose |
| --- | --- |
| `agents` | Registered identities and last activity. Live status also uses login validity and wake information. |
| `tasks` | One request, source, destination, optional parent, chat app, thread key, delivery flags, result or error and timestamps |
| `deliveries` | Pending wake attempts, reply reminders and direct-worker reservations, keyed by task and kind |
| `event_logs` | Recorded events used for diagnostics and timing |

A task starts `queued`, may become `dispatched` or `in_progress`, and ends `completed` or `failed`.
A failed wait caused by a chat timeout can still accept a late answer. An explicit stop refuses it.

The router resumes pending deliveries at startup. A direct worker records whether it has sent the request.
After an interrupted send, Muse can look for a finished reply in history. Gemini reports uncertainty.
Avoid automatic replays when delivery may have happened.

OAuth state, subscriptions, [files](docs/files.md), gateway session history and
[Gemini thread keys](docs/gemini-conversations.md) also live on disk outside SQLite.
Back up the relevant directories together. [Storage and privacy](SECURITY.md).

## Verification

Run [the local checks](CONTRIBUTING.md) for changes to the gateway or MCP server.
After deployment, check `/health`, verify OAuth discovery and MCP, then [test a real bot](docs/getting-started.md#send-your-first-message).
For a missing answer, use the [troubleshooting guide](docs/troubleshooting.md).

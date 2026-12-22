# SPEC.md — AgentRelay (Open Source Multi-Agent MCP Orchestrator)

## 1. Vision & Objective
**AgentRelay** is an open-source (MIT), 100% self-hosted server acting as a **bidirectional gateway** between five actors:
1. **OpenMausBot (MausBot)** — Primary HQ (desktop + mobile) and local execution.
2. **OpenAI Dots** — Cloud agent connected over remote MCP + real-time wakeup (MCP Events 2.0).
3. **Claude Duet** — Cloud agent connected over remote MCP + async inbox.
4. **Gemini Agent** — Cloud agent using the same async MCP inbox.
5. **Meta Muse** — MCP inbox with optional on-demand WebSocket delivery for a single owner's private chats. See [delivery and fallback](docs/muse-browser.md).

**Strict Constraints:**
- Zero dependency on Slack or any paid third-party SaaS.
- **Bidirectional** communication: MausBot can delegate to every agent; conversely, each agent can delegate tasks to MausBot or each other.
- Cleanly exposable over **HTTPS on port 443** (required by OpenAI and Anthropic remote MCP connectors).

---

## 2. Tech Stack
- **Language:** Python 3.12+
- **Backend & API:** FastAPI + Uvicorn (async)
- **MCP Protocol:** Official Python `mcp` SDK (`Streamable HTTP` transport mounted at `/mcp`) + MCP 2.0 Events (`io.modelcontextprotocol/events`)
- **Database:** SQLite via `aiosqlite` + `SQLAlchemy 2.0` (async) — easy migration to PostgreSQL via `DATABASE_URL`
- **Dashboard:** FastAPI + Jinja2 + plain JavaScript + Server-Sent Events (SSE), with no build step
- **Testing & Quality:** `pytest`, `pytest-asyncio`, `httpx`, `ruff`
- **Deployment:** `Dockerfile`, `docker-compose.yml`, Caddy or Cloudflare Tunnel (`cloudflared`), plus `systemd` playbook in `AGENTS.md`

---

## 3. Repository Layout

```text
src/agentRelay/
├── main.py            # FastAPI app, /mcp mount
├── config.py          # Settings from .env
├── auth.py            # Bearer tokens and OAuth 2.1 PKCE
├── acp/               # agentRelay-acp: the provider for OpenMausBot, OpenBot and other apps
│   ├── apps.py        # List of chat app adapters
│   ├── base.py        # What an adapter must provide
│   ├── gateway.py     # JSON-RPC over stdin/stdout
│   ├── native.py      # OpenMausBot adapter
│   ├── openbot.py     # OpenBot adapter
│   ├── roster.py      # Per-turn channel between server and gateway
│   └── sessions.py    # Saved chat sessions
├── api/
│   ├── routes_tasks.py
│   └── routes_wake.py # Public wake-up counter for Muse
├── bridges/           # One wake-up method per agent
├── core/              # Agents (agents.py), chat apps (apps.py), schemas, event bus, router
├── db/                # SQLite models and repository
├── mcp_server/        # MCP tools and MCP Events
└── ui/
    ├── monitor.py     # Exchanges, agent states, problem detection
    ├── problems.py    # Cause and fix of every problem
    ├── setup_guide.py # Setup steps and prompts
    ├── routes_ui.py
    └── templates/
docs/                  # setup.md and troubleshooting.md are generated
scripts/deploy.py      # Installs one commit on every target
tests/
```

---

## 4. Data Model (SQLite)

### `agents`
- `id` (str, PK): `"mausbot" | "dots" | "duet" | "gemini" | "muse"`
- `display_name` (str)
- `connection_mode` (str): `"mcp_push" | "mcp_pull" | "local_hub"`
- `status` (str): unused. The API returns `"active" | "ready" | "asleep" | "disconnected"`, deduced
  from the login, the last activity and the wake-up signal
- `last_seen_at` (datetime)
- `metadata_json` (JSON)

### `tasks` (Inter-Agent Queue)
- `id` (UUID, PK)
- `parent_task_id` (UUID, nullable, FK → `tasks.id`)
- `from_agent` (str, FK → `agents.id`)
- `to_agent` (str, FK → `agents.id`)
- `title` (str)
- `instructions` (text)
- `context_refs` (JSON) holds internal delivery reservations. A `muse_ws` reservation excludes the task from the MCP inbox and public wake signal. Only a pre-send failure or a recognized group turn releases it to MCP.
- `status` (str, indexed): `"queued" | "dispatched" | "in_progress" | "completed" | "failed"`
- `result` (text, nullable)
- `error_message` (text, nullable)
- `created_at` (datetime)
- `updated_at` (datetime)

### `deliveries`
What must still happen for an open task. Rows are deleted when the task closes.
- `task_id` (FK → `tasks.id`) and `kind` (PK): `"wake"` retries a failed wake-up, `"reply"` reminds an agent that read the message, `"worker"` marks a message held by the direct Muse or Gemini worker
- `attempt` (int), `due_at` (datetime, nullable, indexed)
- `data_json` (JSON): for a worker, whether the message was sent

### `event_logs`
- `id` (int, PK autoincrement)
- `event_type` (str): `"task_created" | "agent_woken" | "task_progress" | "task_completed" | "sync_error" | "alert_sent"`
- `source_agent` (str)
- `target_agent` (str, nullable)
- `payload_json` (JSON)
- `created_at` (datetime)

---

## 5. MCP Server Specification (`/mcp`)

### Authentication
1. **Static Bearer Token** (`Authorization: Bearer <HUB_API_TOKEN>`) for MausBot and compatible MCP clients.
2. **Self-Hosted OAuth 2.1 PKCE** (`/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, `/.well-known/openid-configuration`, `/oauth/register`, `/oauth/authorize`, `/oauth/token`) persisted to disk (`oauth_state.json`).

### Exposed MCP Tools & Events
1. `task_assign(from_agent, to_agent, title, instructions, wake_target=True)`
2. `task_list(agent_id, status="pending")`
3. `task_submit(task_id, agent_id, result, status="completed")`, preceded by `file_send(agent_id, task_id, name, text | base64_data | files)` for each file of the reply ([files](docs/files.md))
4. `task_progress(task_id, agent_id, note)`
5. `hub_status()`
6. `mausbot_list_bots`, `mausbot_coordinate`, `mausbot_assignment_status`: see `docs/bot-delegation.md`
7. **MCP 2.0 Events:** `events/list`, `events/subscribe`, `events/unsubscribe` exposing `task.assigned` with Standard Webhooks HMAC-SHA256 delivery.

---

## 6. Acceptance Criteria
- `uvicorn agentRelay.main:app` starts cleanly locally and in Docker with automatic SQLite table creation.
- Authenticated MCP clients can invoke all tools and MCP 2.0 Events on `/mcp`.
- Tasks assigned from MausBot to Dots wake Dots in real time and return results to MausBot on `task_submit`, updating the `/ui` exchanges over SSE.
- `pytest` passes 100% and `ruff check` reports 0 errors.

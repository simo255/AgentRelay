# AGENTS.md — AI-Agent Setup Playbook & Battle-Tested Pitfalls

This playbook enables an **AI coding agent** to deploy **AgentRelay** (OpenMausBot ↔ OpenAI Dots and Meta Muse) on an Ubuntu VPS on the first try without hitting the MCP 2.0 / OAuth pitfalls encountered in production.

---

## 1. Pre-Flight Inspection (Run on the VPS First)

```bash
uname -a
python3 --version          # Python 3.12+ required
which docker caddy nginx 2>/dev/null || true
ss -tulpn | grep -E ':(80|443|8200|8799|8800)\b' || true
free -h && df -h /
```

- If Docker is not installed or the VPS has ≤ 2 GB RAM, prefer a **native Python venv + `systemd` + Caddy** deployment (~80 MB RAM).
- Check if OpenMausBot is already running locally (typically on `127.0.0.1:8799` with inbound webhooks on `127.0.0.1:8800/hooks/...`).

---

## 2. Deterministic Ubuntu VPS Deployment

### Step 1 — Code & Virtualenv (`/opt/agentRelay`)

```bash
mkdir -p /opt/agentRelay/data /opt/agentRelay/secrets
# Copy the repository into /opt/agentRelay, then:
python3 -m venv /opt/agentRelay/.venv || (apt-get update && apt-get install -y python3-venv && python3 -m venv /opt/agentRelay/.venv)
/opt/agentRelay/.venv/bin/pip install --upgrade pip -q
/opt/agentRelay/.venv/bin/pip install -q /opt/agentRelay
```

### Step 2 — Generate `/opt/agentRelay/.env` (`chmod 600`)

Replace `<PUBLIC_HOST>` with your domain (or `<DASHED-IP>.sslip.io` for instant Let's Encrypt HTTPS without DNS setup):

```bash
python3 - <<'PY'
import pathlib, secrets
env_path = pathlib.Path('/opt/agentRelay/.env')
if not env_path.exists():
    env_path.write_text(f"""HUB_BASE_URL=https://<PUBLIC_HOST>
HUB_API_TOKEN={secrets.token_urlsafe(32)}
HUB_OAUTH_ADMIN_PASSWORD={secrets.token_urlsafe(18)}
UI_USERNAME=admin
UI_PASSWORD={secrets.token_urlsafe(18)}
OAUTH_STATE_PATH=/opt/agentRelay/data/oauth_state.json
DATABASE_URL=sqlite+aiosqlite:////opt/agentRelay/data/agentRelay.db

MAUSBOT_MCP_URL=
MAUSBOT_WEBHOOK_URL=http://127.0.0.1:8800/hooks/<YOUR_HOOK_ID>/<YOUR_HOOK_SECRET>
MAUSBOT_WEBHOOK_SECRET=
MAUSBOT_TIMEOUT_SEC=15.0

DOTS_MCP_EVENTS_ENABLED=true
DOTS_EVENT_WEBHOOK_URL=
MCP_SUBSCRIPTIONS_PATH=/opt/agentRelay/data/mcp_subscriptions.json
""", encoding='utf-8')
    env_path.chmod(0o600)
PY
```

### Step 3 — `systemd` Service (`/etc/systemd/system/agentRelay.service`)

```ini
[Unit]
Description=AgentRelay (Multi-Agent MCP Orchestrator)
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/opt/agentRelay
EnvironmentFile=/opt/agentRelay/.env
ExecStart=/opt/agentRelay/.venv/bin/uvicorn agentRelay.main:app --host 127.0.0.1 --port 8200
Restart=always
RestartSec=3
RuntimeDirectory=agent-relay
RuntimeDirectoryMode=0700
TimeoutStopSec=5

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now agentRelay
```

### Step 4 — Caddy HTTPS (:443) + Cloud Firewall

> **Important:** Verify that TCP ports **80** and **443** are open in the VPS provider's Security Group / cloud firewall, otherwise Caddy ACME issuance will fail with `Timeout during connect`.

```caddyfile
<PUBLIC_HOST> {
    reverse_proxy 127.0.0.1:8200 {
        flush_interval -1
    }
}
```

```bash
systemctl enable --now caddy && systemctl reload caddy
```

---

### Step 5 — Updates

Do not copy files by hand. From a computer with the repository, copy `deploy.example.toml` to
`deploy.toml` once, then:

```bash
python scripts/deploy.py --check     # what differs from HEAD, changes nothing
python scripts/deploy.py             # install HEAD everywhere
python scripts/deploy.py --ref REF   # install another commit, for example to go back
```

It builds one wheel from the commit and refuses uncommitted changes. It then installs the wheel on
the server and on every other gateway copy, compares each file and waits for `/health` to report
the new version, such as `0.1.0+g1a2b3c4d5e6f`. If a step fails on a target, it puts back that
target's previous version. Backups stay in `deploy-backups`, next to each virtualenv.

It does not change `.env`, systemd or the Muse worker (`muse-ws.cjs`). Gateway processes that are
already running keep the old code until their app starts new ones.

---

## 3. Automated Post-Deployment Verification Script

Run these checks from an external machine to validate HTTPS, zero `307` redirects, OAuth discovery, and MCP 2.0 Events:

```python
import httpx

BASE = "https://<PUBLIC_HOST>"
TOKEN = "<HUB_API_TOKEN>"
HDR = {
    "Authorization": f"Bearer {TOKEN}",
    "Accept": "application/json, text/event-stream",
}

assert httpx.get(f"{BASE}/health", timeout=15).status_code == 200
assert httpx.get(f"{BASE}/.well-known/oauth-protected-resource", timeout=15).status_code == 200
assert httpx.get(f"{BASE}/.well-known/openid-configuration", timeout=15).status_code == 200

# /mcp without trailing slash must NOT return 307
unauth = httpx.post(
    f"{BASE}/mcp",
    json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    follow_redirects=False,
)
assert unauth.status_code == 401

# MCP 2.0 server/discover must advertise events: {}
disc = httpx.post(
    f"{BASE}/mcp",
    headers={**HDR, "MCP-Protocol-Version": "2026-07-28", "mcp-method": "server/discover"},
    json={
        "jsonrpc": "2.0",
        "id": 1,
        "method": "server/discover",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
    },
    follow_redirects=False,
)
assert disc.status_code == 200
assert "events" in disc.json()["result"]["capabilities"]

# events/list must expose task.assigned
ev = httpx.post(
    f"{BASE}/mcp",
    headers=HDR,
    json={"jsonrpc": "2.0", "id": 2, "method": "events/list"},
)
assert ev.status_code == 200
assert ev.json()["result"]["events"][0]["name"] == "task.assigned"
print("ALL CHECKS PASSED")
```

Verify the ACP Gateway CLI is installed and responds to `initialize` on stdin/stdout:

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n' | \
  /opt/agentRelay/.venv/bin/agentRelay-acp --target dots --base-url http://127.0.0.1:8200 --sessions-path /tmp/acp_check.json
rm -f /tmp/acp_check.json
```

Then connect each agent with [docs/setup.md](docs/setup.md). To let bots ask each other, see [docs/bot-delegation.md](docs/bot-delegation.md).

---

## 4. Battle-Tested Pitfalls Solved in This Repo (Do Not Regress)

1. **`server/discover` vs `initialize` (MCP 2.0):**
   On connector *Refresh* in ChatGPT/Dots, the client calls `server/discover` (not `initialize`). `MCPEventsMiddleware` in `src/agentRelay/mcp_server/server.py` injects `capabilities.events = {}` and `extensions["io.modelcontextprotocol/events"] = {}` into **both** methods, and preserves `protocolVersion: "2026-*"`.
2. **`307` Redirects on `/mcp`:**
   Starlette `app.mount("/mcp", ...)` redirects `/mcp` → `/mcp/` with `307`, which breaks strict MCP clients and OAuth challenges. `MCPPathNormalizeMiddleware` rewrites `/mcp` → `/mcp/` internally before routing.
3. **Exact `events/subscribe` Response Shape for OpenAI Dots:**
   If `events/subscribe` omits `id` (in addition to `subscriptionId`), `cursor`, `truncated`, and `refreshBefore`, OpenAI immediately calls `events/unsubscribe` and shows *"The task service returned an unexpected error"*. The callback verification challenge must also be signed with **Standard Webhooks HMAC-SHA256** (`v1,<base64>`) and include `X-MCP-Subscription-Id`.
4. **OAuth & MCP Subscription Persistence Across Restarts:**
   OAuth clients/tokens (`oauth_state.json`) and `events/subscribe` webhooks (`mcp_subscriptions.json`) are persisted on disk. `/oauth/authorize` also allows admin-approved reconnects for previously unseen `client_id`s (preventing `Unknown client_id` after restarts).
5. **`task_list` Defaults to `status="pending"`:**
   When `DotsBridge.wake()` pushes a `task.assigned` event, the task transitions to `status="dispatched"`. `task_list` therefore defaults to `status="pending"` (`queued`, `dispatched`, `in_progress`) so Dot immediately sees dispatched tasks upon waking up.
6. **`agent_id` Alias Normalization:**
   LLMs frequently pass `"chatgpt"`, `"openai"`, or `"openmausbot"`. `normalize_agent()` in `core/agents.py`, where every agent is defined once, maps these aliases to canonical IDs (`dots`, `mausbot`, `duet`, `gemini`, `muse`), and `MCPServer(instructions=...)` steers models toward `task_assign` for messaging.
7. **Multi-Host OAuth Metadata:**
   `auth.py` dynamically resolves `Host` / `X-Forwarded-Proto` for `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`, and `/.well-known/openid-configuration`.
8. **`TimeoutStopSec=5` in `systemd`:**
   The `/ui/stream` SSE endpoint keeps connections open; without `TimeoutStopSec=5`, `systemctl restart agentRelay` stalls for 30 seconds before killing Uvicorn.
9. **Delivery state lives in the database:**
   Wake-up retries, reminders and messages held by a direct worker are rows of `deliveries`, and `AgentRouter.start()` continues them after a restart. Never keep such state only in memory. A message marked `sent` is never sent again: Muse's reply is read from its history, and Gemini's is reported as uncertain.
10. **Subscriptions belong to a login:**
   `events/subscribe` only accepts the agent of the caller's own token, except with the admin token. Subscribing again to the same address replaces the old subscription, and an expired one receives nothing.

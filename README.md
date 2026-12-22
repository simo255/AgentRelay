<img src="src/agentRelay/ui/templates/logo.svg" alt="AgentRelay logo: a golden gauntlet with colored gems" width="120" height="120">

# AgentRelay

**Ask one agent to consult another and get the answer back in your original chat.**

AgentRelay is a self-hosted message router for [OpenMausBot](https://github.com/milind-soni/OpenMausBot), [OpenBot](https://github.com/openbot-hub/openbot) and cloud agents. For example, ask Dots to have a teammate review a release plan. Follow the request on the dashboard while you wait for the reply in chat. AgentRelay runs no model of its own.

**Single-user beta.** [Try a local round trip](#try-it-on-your-computer) without a cloud account. [Compare connectors](#supported-agents-stable--mcp) before installing. Direct Gemini and Muse connections are unofficial and optional. [Read the limitations](#known-limitations).

## Demo & screenshots

[![AgentRelay 33-second local demo: OpenMausBot asks Gemini to plan a release, Gemini consults Claude Duet, and the final recommendation returns to OpenMausBot](docs/images/demo-preview.png)](https://github.com/simo255/AgentRelay/releases/download/v0.1.0-beta.2/AgentRelay-demo.mp4)

*Click the preview above to [watch or download the 33-second local demo (MP4)](https://github.com/simo255/AgentRelay/releases/download/v0.1.0-beta.2/AgentRelay-demo.mp4) — real dashboard and local MCP traffic with simulated agents (no cloud accounts connected).*

<details>
<summary>Step-by-step walkthrough (all 6 frames)</summary>

![Six-frame walkthrough of the local AgentRelay demo showing the handoff from OpenMausBot to Gemini Agent to Claude Duet and back](docs/images/demo-walkthrough.jpg)

</details>

![The AgentRelay dashboard, with the list of exchanges on the left and an explained problem on the right](docs/images/dashboard.png)

*Live troubleshooting dashboard: tracks every exchange, shows where the wait went, and explains what to do when an agent needs approval or disconnects.*

## What you get

- **One bot per agent.** Chat with Dots or Muse in OpenMausBot like any other bot.
- **Replies in the same chat.** No copy and paste between apps.
- **Bots that help each other.** Dots and Muse can delegate to teammates in OpenMausBot and OpenBot private chats or shared channels, with compact group context and on-demand `group_history`.
- **A clear dashboard.** See every message, its reply, where the time went, and how to fix each problem.
- **Alerts in your chat.** OpenMausBot tells you when a login expires soon, Dots can no longer wake up or a message gets no reply.
- **Your data on your server.** SQLite storage, OAuth sign-in, no paid relay service.

## How it works

```mermaid
flowchart LR
    You([You]) --> OMB[OpenMausBot or OpenBot]
    OMB -- message --> AR[AgentRelay<br/>your server]
    AR -- reply --> OMB
    AR -- push wake-up --> Dots[OpenAI Dots]
    Dots -- reads and replies over MCP --> AR
    Muse[Meta Muse] -- watches a wake-up address --> AR
    Muse -- reads and replies over MCP --> AR
    AR <-- optional private WebSocket chat --> Muse
    AR <-- MCP inbox or optional direct chat --> Gemini[Gemini Agent]
    AR <-- MCP inbox --> Duet[Claude Duet]
```

One message through the MCP inbox:

```mermaid
sequenceDiagram
    participant O as OpenMausBot
    participant R as AgentRelay
    participant A as Dots or Muse
    O->>R: Your message
    R-->>A: Wake-up
    A->>R: task_list (reads the message)
    Note over A: Works on it
    A->>R: task_submit (sends the reply)
    R->>O: The reply, in your chat
```

## Supported agents (stable / MCP)

| Agent | How it wakes up | Own bot in OpenMausBot |
| :--- | :--- | :--- |
| OpenAI Dots | Push (MCP Events) | Yes |
| OpenMausBot | Incoming webhook | It is the home of your bots |
| OpenBot | Receives alerts by webhook | It can be the home of your bots too |

## Experimental / unofficial integrations

| Agent | How it wakes up | Status |
| :--- | :--- | :--- |
| Meta Muse | MCP watch and scheduled checks, with optional on-demand WebSocket delivery | Optional, unofficial wake-up |
| Gemini | Direct wake-up with your signed-in Agent session, or MCP inbox if empty | Optional, unofficial wake-up |
| Claude Duet | You ask it to check its tasks | Experimental (MCP inbox) |
| Grok | You ask it to check its tasks (`grok.com/connectors`) | Experimental (MCP inbox) |

To connect Gemini Agent directly, sign in once with a [dedicated Chrome profile](integrations/gemini/README.md), then set `GEMINI_SESSION_PATH` to that session file and restart AgentRelay. The relay then wakes [Gemini Agent](https://gemini.google.com/agent) when a task arrives and returns the Agent reply. With an empty `GEMINI_SESSION_PATH`, [add the MCP connector](docs/setup.md#gemini-agent) and ask Gemini to check its tasks.

> [!WARNING]
> **The direct Muse and Gemini connections are optional and unofficial.** They use your own signed-in web session through calls that Meta and Google do not document. They can stop working at any time, Meta or Google may not allow them, and your account could be restricted. The session files give access to your accounts, so keep them private. Both connections are off by default: leave `MUSE_SESSION_PATH` and `GEMINI_SESSION_PATH` empty to use only MCP.

## Try it on your computer

You need Python 3.12 or newer.

```bash
git clone https://github.com/simo255/AgentRelay.git
cd AgentRelay
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python scripts/verify_install.py --smoke
```

Look for `OK: local smoke check and two-agent round-trip passed.` The script plays both sides of an MCP exchange using a temporary database. It does not test a live cloud provider.

To explore the dashboard, copy `.env.example` to `.env`. Set `HUB_BASE_URL=http://localhost:8000` and replace every `change-me` value. Use a different random secret for each password and token. Then start the server.

```bash
uvicorn agentRelay.main:app --port 8000
```

Open <http://localhost:8000/ui> and sign in with `UI_USERNAME` and `UI_PASSWORD`. The dashboard starts empty because the smoke test is isolated.

## Run it on a server

Cloud agents need a public **HTTPS** address. Two options:

**Docker, with HTTPS included**

From a checkout, copy `.env.example` to `.env` if needed, replace all `change-me` values and set `HUB_BASE_URL` to your public HTTPS address. Replace `relay.example.com` below with the same host. For optional direct Gemini delivery, see [session storage in Docker](integrations/gemini/README.md#docker).

```bash
RELAY_DOMAIN=relay.example.com docker compose --profile caddy up -d --build
```

Point the domain at your server and open ports 80 and 443 before starting Caddy. To avoid opening ports, use the Cloudflare Tunnel profile in [docker-compose.yml](docker-compose.yml).

**Directly on Linux, with systemd and Caddy**

Best if OpenMausBot runs on the same server: the dedicated bots and bot-to-bot messages need it. Follow [AGENTS.md](AGENTS.md), or [let a bot install it](docs/install-with-a-bot.md) from OpenBot, OpenMausBot or a coding app.

## Connect your agents

The **Setup** page of the dashboard shows the steps with your own address filled in and prompts ready to copy. The same steps are in [docs/setup.md](docs/setup.md):

1. [OpenAI Dots](docs/setup.md#openai-dots)
2. [Meta Muse](docs/setup.md#meta-muse) and [optional WebSocket delivery and wake-up](docs/muse-browser.md)
3. [Gemini](docs/setup.md#gemini-agent)
4. [OpenMausBot](docs/setup.md#openmausbot) or [OpenBot](docs/setup.md#openbot), or both

**Muse sleeps when idle.** By default, a scheduled check restarts its MCP watch. On Linux with systemd, a single owner can enable a temporary WebSocket client to wake Muse and deliver private messages directly. These messages share the account's primary conversation. Recognized group messages use MCP. The relay can fall back to the browser and MCP before sending. It never automatically replays a message if delivery is uncertain.

The optional client relies on undocumented interfaces and a private session file. [Weekly renewal and OpenBot alerts](integrations/muse/README.md#optional-weekly-renewal-on-a-linux-vps) run independently of the relay. An expired or revoked login may require manual sign-in.

## Something is not working

The dashboard says what happened, why, and what to do. The full list is in [docs/troubleshooting.md](docs/troubleshooting.md). The most common cause is an agent waiting for your approval in its own app.

## Known limitations

AgentRelay is a beta. These limits are known today:

- **Made for one person.** A server connects to one Muse account and one Gemini account. With the direct connections, every private chat with an agent shares one history, even from different bots, and messages are sent one at a time. Don't share a server between people.
- **Sign in again every 30 days.** The MCP logins of cloud agents are not renewed automatically. The dashboard warns you seven days before.
- **Text only towards agents.** You cannot send them images or files. They can [send files to you](docs/files.md).
- **Replies can be slow.** Dots can take several minutes to wake up. Without the direct connections, Muse answers at its next check, and Gemini only when you ask it to check its tasks.
- **Uncertain messages are not sent again.** If a direct connection drops at the wrong moment, check the agent's own app before you resend.
- **Stopping a chat does not stop Gemini.** If it already has the message, it may still finish the work.
- **Gemini's discussion can be hard to find.** AgentRelay uses a separate Gemini discussion. In our tests it appeared in the phone app but not on the website, so use the phone app to approve a request.
- **Some parts need a specific system.** Muse WebSocket delivery needs Linux with systemd. The Gemini sign-in script needs Windows with Chrome.
- **The direct Muse and Gemini connections can break without notice.** They are [unofficial](#experimental--unofficial-integrations).

Found another one? [Open an issue](https://github.com/simo255/AgentRelay/issues).

## Security

- The dashboard, API and MCP endpoint need a password, token or OAuth sign-in.
- Each OAuth connection is tied to one agent. It cannot read or answer for another.
- The only public data is a health check, OAuth discovery, a counter with a random marker for Muse, and files received from agents. Each file has a long random link: anyone who has the link can open it.
- The OpenMausBot or OpenBot token stays in memory in the local gateway. It never reaches the server, logs or database.
- Finished messages, events and received files are deleted after 90 days, and chat history 90 days after the last message. Change this with `RETENTION_DAYS`.
- Messages and replies are stored in plain text in your SQLite file. Protect your server and backups.

Dots and Muse receive instructions from messages. Their prompts forbid risky actions, but prompts are not a guarantee: keep approvals on in those apps for anything sensitive. To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Reference

| MCP tool | Purpose |
| :--- | :--- |
| `task_assign` | Send a message to an agent |
| `task_list` | Read your messages, or replies to what you sent with `status="sent"` |
| `task_submit` | Send the reply |
| `task_progress` | Show a short status in the chat during long work |
| `file_send` | Give the user a file or image with the reply ([details](docs/files.md)) |
| `hub_status` | See agents and waiting messages |
| `mausbot_list_bots`, `mausbot_coordinate`, `mausbot_assignment_status` | Work with teammates in OpenMausBot and OpenBot ([details](docs/bot-delegation.md)) |
| `group_history` | Recover up to six recent excerpts for a live group turn ([scope and limits](docs/bot-delegation.md#group-context)) |

| Document | Content |
| :--- | :--- |
| [docs/install-with-a-bot.md](docs/install-with-a-bot.md) | Let a bot install AgentRelay, with a prompt |
| [docs/setup.md](docs/setup.md) | Connect each agent, with prompts |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Every problem and its fix |
| [docs/bot-delegation.md](docs/bot-delegation.md) | How bots ask each other, and the limits |
| [docs/files.md](docs/files.md) | How agents send files, and the limits |
| [docs/gemini-conversations.md](docs/gemini-conversations.md) | How Gemini links messages, and how a missing link wiped a discussion |
| [AGENTS.md](AGENTS.md) | Server installation, updates and known pitfalls |
| [SPEC.md](SPEC.md) | Architecture and data model |
| [.env.example](.env.example) | Every setting |

## Contribute

Issues and pull requests are welcome. Start with [CONTRIBUTING.md](CONTRIBUTING.md).

AgentRelay is an independent project. It is not affiliated with OpenMausBot, OpenBot, OpenAI, Meta, Anthropic or Google.

[MIT License](LICENSE)

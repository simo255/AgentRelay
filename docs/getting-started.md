[Documentation](README.md) / Getting started

# Get one reply in your chat

We'll connect **OpenAI Dots to OpenBot** as an example. Substitute [another agent](../README.md#which-agents-can-i-connect) or [OpenMausBot](setup.md#openmausbot) if you prefer.
If your server is already online, [skip to the connections](#connect-both-ends).

```mermaid
flowchart LR
    C["Your chat app"] <-->|"ACP gateway"| R["Your server"]
    R <-->|"MCP connector"| A["Your agent"]
```

## Try it locally

This optional check uses Python 3.12+ and Git. Start in a new folder. Use `python3` in place of `python` if needed.

```bash
git clone https://github.com/simo255/AgentRelay.git
cd AgentRelay
python -m venv .venv
```

**macOS or Linux**

```bash
.venv/bin/python -m pip install -e .
.venv/bin/python scripts/verify_install.py --smoke
```

**Windows PowerShell**

```powershell
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\python.exe scripts/verify_install.py --smoke
```

Look for `OK: local smoke check and two-agent round-trip passed.`
The script plays both sides. It sends a task, reads it, submits a reply and checks the sender's inbox.
It uses a temporary database and exits. No cloud provider participates.

<details>
<summary>Optional · Open the dashboard on this computer</summary>

Copy `.env.example` to `.env` in the repository root. Use `HUB_BASE_URL=http://localhost:8000`
and [set the four credentials](#choose-your-credentials). Leave webhooks and session paths empty.
Start the server from the repository root.

```bash
.venv/bin/python -m uvicorn agentRelay.main:app --host 127.0.0.1 --port 8000
```

On Windows use `.\.venv\Scripts\python.exe -m uvicorn agentRelay.main:app --host 127.0.0.1 --port 8000`.

Open [localhost:8000/ui](http://localhost:8000/ui). Sign in with `UI_USERNAME` and `UI_PASSWORD`.
An empty **Exchanges** page is expected. The local check leaves no conversations behind. Stop with Ctrl+C.

</details>

## Put the server online

Cloud agents must reach your server over HTTPS. Use a hostname you control, such as
`relay.example.com` in the examples. Point it at your server before starting HTTPS.
Pick **one** installation method.

- **Docker with Caddy** works well with OpenBot on a separate computer. Follow the steps below.
- **Native Linux with systemd and Caddy** is the simplest route for OpenMausBot delegation on the same machine. Follow [the Ubuntu guide](linux.md) through verification, then [connect both ends](#connect-both-ends).
- **Assisted installation** gives a coding agent a [copyable prompt](install-with-a-bot.md). Keep sign-ins and approvals in your hands.

### Choose your credentials

For Docker or a local dashboard, work from the repository root. Copy [`.env.example`](../.env.example)
to `.env` once. Keep an existing file if you have one. Replace **every** `change-me` value.

| Setting | Where you'll use it |
| --- | --- |
| `UI_USERNAME` | Your dashboard username, e.g. `relay-owner`. Public servers reject `admin`. |
| `UI_PASSWORD` | Password for `/ui` |
| `HUB_OAUTH_ADMIN_PASSWORD` | Approval page when connecting each cloud agent |
| `HUB_API_TOKEN` | Full access for your trusted gateway and admin tools |

Generate a different value for each password and the token. Run this three times in a private terminal
or use a password manager. Never paste these values into chat.

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### Docker with Caddy

On the server, install Docker with Compose. If needed, clone the repository as in the local test.
You can skip the Python environment on the Docker host. Set `HUB_BASE_URL=https://relay.example.com`
in `.env` with your own hostname and no trailing slash. Open TCP ports 80 and 443 for Caddy.
Keep the application's own port private.

```bash
RELAY_DOMAIN=relay.example.com docker compose --profile caddy up -d --build
docker compose ps
curl -fsS https://relay.example.com/health
```

Use your hostname in **both** commands. Expect `"status":"ok"` and a version.
Open `https://relay.example.com/ui` and sign in. If HTTPS fails, check DNS, firewall rules
and `docker compose --profile caddy logs caddy`. Another web server may already own those ports.

The [Compose file](../docker-compose.yml) mounts `./data` at `/app/data`. Back it up privately.
After changing `.env`, run the same Compose command again with your domain so the container picks up the values.

<details>
<summary>Already using a Cloudflare Tunnel?</summary>

Use the `cloudflared` profile instead of Caddy. Set `CLOUDFLARE_TUNNEL_TOKEN` in your private environment,
route the public hostname to `http://agentrelay:8000` in the tunnel and keep `HUB_BASE_URL` on HTTPS.
Run `docker compose --profile cloudflared up -d --build`. Verify the same public health URL.
Cloud connectors need to reach OAuth discovery and MCP without an extra interactive sign-in layer.

</details>

## Connect both ends

Open **Setup** at your public `/ui` address so the copy buttons use the correct hostname.

1. **In the agent's app**, [connect Dots](setup.md#openai-dots) to `https://relay.example.com/mcp`.
   Approve the `dots` identity and send the subscription prompt. You can skip the optional standing permissions.
2. **On the computer running your chat app**, [add the OpenBot provider](setup.md#openbot).
   The gateway takes the base URL **without** `/mcp`. Set `--target dots --only-target` and give it its own writable session file.
3. **In OpenBot**, create a bot using that provider. If you're using [OpenMausBot](setup.md#openmausbot),
   select the provider as the bot's default model. Leave delegation and alerts for later.

![Setup shows the path from chat to server to agent, the connector tabs and the Dots MCP address.](images/setup.png)

## Send your first message

Send this **in the new bot's chat**.

> Reply with exactly OK.

Check both ends. The exchange should show **Answered** in the dashboard and **OK** should appear back
in the same chat. The dashboard's **New message** button tests a separate request and skips the gateway.

- **No exchange?** Verify the command path, the token and the provider assigned to the bot. Start a fresh chat.
- **Delivered but no answer?** Open the agent's own app. Check approvals and ask it to read its AgentRelay tasks.
- **Answered but the chat stayed empty?** [Check the return path](troubleshooting.md#answered-but-my-chat-is-empty).

Next, [add another bot](setup.md), [send a file](files.md) or [ask for a second opinion](bot-delegation.md).

[Documentation](README.md) / [Getting started](getting-started.md) / Assisted installation

# Let a coding agent install AgentRelay

Use a coding agent that can already run commands on your machine or server.
You'll approve infrastructure changes and connect your own accounts.

## Before you start

- Have an Ubuntu server with Python 3.12+ and an existing way for the agent to run commands there.
  If using SSH, keep the key on your computer.
- Point a hostname at the server. Open TCP ports 80 and 443 for Caddy.
  If you have a reverse proxy already, tell the agent to preserve it.
- Decide where OpenBot or OpenMausBot runs. The gateway belongs on **that computer**.
  For OpenMausBot delegation, put it on the same Linux server as the relay.

## Copy this prompt

Replace the three bracketed values. Leave passwords, account cookies and keys out of the chat.

```text
Install AgentRelay using the native Ubuntu instructions.
Server = <user@server or this computer>
Public hostname = <relay.example.com>
Chat app and machine = <OpenBot on this computer or OpenMausBot on the server>

Use https://github.com/simo255/AgentRelay and docs/linux.md.
Inspect the server first. Tell me about any existing relay, proxy, firewall
or port conflicts before making changes. Preserve existing data and services.
Use the existing SSH setup. Never display tokens, passwords or .env contents.

Set up HTTPS, the service and storage. Keep optional sessions and webhooks
disabled. Run the public health check and the server verifier. Keep the token
on the server. Install the matching ACP gateway on the chat computer if you
have access to it. Use docs/setup.md for that app.

Finish with the dashboard URL, the private file where I can find credentials,
the full gateway executable path, the checks that passed and what remains
for me to connect. Leave account sign-ins and approvals to me.
```

## Finish the connection

1. Open `/opt/agentRelay/.env` privately on the server. Sign in at `/ui` with `UI_USERNAME` and `UI_PASSWORD`.
2. [Connect one agent](setup.md) using the **Setup** page. Enter `HUB_OAUTH_ADMIN_PASSWORD` only on the approval page.
3. [Add the provider and send a test message](getting-started.md#connect-both-ends).
   Keep `HUB_API_TOKEN` in the trusted gateway environment.

You're done when **OK** appears in the bot's chat and **Answered** appears in Exchanges.
If either is missing, [trace the message](troubleshooting.md).

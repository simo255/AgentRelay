# Let a bot install AgentRelay

A bot that can run commands can do most of the installation for you, from OpenBot, OpenMausBot or any coding app. You keep the passwords, sign-ins and approvals.

Use a bot that already works without AgentRelay, such as a local coding agent. Dots, Muse and Gemini cannot do it: they only reach your chat once AgentRelay runs.

## Who does what

| The bot | You |
| :--- | :--- |
| Installs the server, HTTPS and the service | Provide an Ubuntu server and an address |
| Installs the gateway on the computer that runs OpenBot | Open ports 80 and 443 at your server provider |
| Checks that everything answers | Read the passwords on the server and type them yourself |
| Tells you the next step | Add and approve the connector in each cloud agent |
| | Add the provider, its token and the bot in OpenBot or OpenMausBot |

## 1. Prepare

- **A server.** Ubuntu with Python 3.12 or newer. The bot must run on it, or reach it with an SSH key that already works. Never paste a password or a private key in the chat.
- **An address.** A domain or a free DuckDNS name that points to the server. An `sslip.io` address also works for Dots, but Muse refuses it.
- **Approvals on.** The bot changes a server with administrator rights, so keep its command approvals on and read what it asks.

## 2. Send this to the bot

Replace the two values at the top first.

```text
Install AgentRelay for me.
Server: <user@server, or "this computer">
Address: <relay.example.com>

Clone https://github.com/simo255/AgentRelay and follow AGENTS.md, sections 1 to 3, for an Ubuntu server.

Rules:
- Start with the checks of section 1 and show me your plan before you change anything.
- If AgentRelay, another website or another service is already there, stop and ask me. Never replace an existing .env, web server configuration or database.
- Never show a password, token or the content of .env in this chat. Tell me which file to open instead.
- Leave MAUSBOT_WEBHOOK_URL empty. Leave the optional Muse and Gemini sessions off.
- If ports 80 or 443 are closed at my provider, tell me what to open and wait.

Then install the gateway on the computer that runs OpenBot: follow step 1 of the OpenBot section in docs/setup.md. Skip this if I use OpenMausBot on the same server.

Finish with the checks of section 3. Run them on the server so that the token stays there. Tell me what passed, what failed, the full path of agentRelay-acp, and what I must do next.
```

## 3. Finish yourself

1. On the server, open `/opt/agentRelay/.env`. `UI_USERNAME` and `UI_PASSWORD` open the dashboard, at `/ui` on your address. `HUB_OAUTH_ADMIN_PASSWORD` approves each connector.
2. Open the **Setup** page of the dashboard. It shows the steps for [each cloud agent](setup.md) with your own address. Paste the Dots and Muse prompts yourself: Dots does not trust permissions that arrive inside a task.
3. Add the provider and the bot in [OpenBot](setup.md#openbot) or [OpenMausBot](setup.md#openmausbot). Type the token in the settings of the app, never in a chat.

**It works when:** You send “Reply with OK” to the new bot and its reply arrives in your chat.

If not, the dashboard says what happened. See also [troubleshooting](troubleshooting.md).

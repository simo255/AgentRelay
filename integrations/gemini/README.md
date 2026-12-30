[Documentation](../../docs/README.md) / Gemini Agent

# Receive Gemini replies automatically

The [MCP connector](../../docs/setup.md#gemini-agent) lets Gemini check for messages when you ask.
Direct delivery also lets the relay start a Gemini Agent turn and capture its reply when a message arrives.

> [!WARNING]
> This optional integration uses a signed-in Google web session and undocumented calls.
> It can break, may be disallowed and could lead to account restrictions.
> Anyone who gets the session file may gain account access. Keep it out of Git, chat, logs and screenshots.

## Sign in

The export helper expects Windows with Chrome installed in its default location.
From a [checkout with AgentRelay installed](../../docs/getting-started.md#try-it-locally), run:

```powershell
.\.venv\Scripts\python.exe -m pip install playwright
.\.venv\Scripts\python.exe integrations/gemini/login.py
```

A dedicated Chrome profile opens. Sign in, visit [Gemini Agent](https://gemini.google.com/agent)
and close that window. The helper saves `.agentrelay-gemini/session.json` under your home folder.

## Turn it on

1. Transfer the session privately to the server. On native Linux use `/opt/agentRelay/secrets/gemini_session.json`,
   owned by the relay account with mode `0600` inside its private writable directory.
2. Set `GEMINI_SESSION_PATH` in `.env` to that absolute path. For containers, use the [Docker path](#docker).
3. Restart the service. Add a bot with `--target gemini --only-target` and its own sessions file.
4. [Send a test message](../../docs/getting-started.md#send-your-first-message).
   Confirm it comes back without manually checking the inbox. Check the phone app for any pending approval.

To revert to the inbox, clear `GEMINI_SESSION_PATH` and restart or recreate the service.

## Docker

The supplied Compose file mounts `./data` at `/app/data`. Use a private subdirectory outside `data/files`.
On the Linux host, from the repository root:

```bash
install -d -m 700 ./data/gemini
install -m 600 /path/to/session.json ./data/gemini/gemini_session.json
```

Set `GEMINI_SESSION_PATH=/app/data/gemini/gemini_session.json` in `.env`.
Run `docker compose up -d --force-recreate agentrelay` using the original project and environment.
A plain container restart does not reload `.env`. Keep the directory writable so the relay can replace
the file atomically and save thread IDs alongside it.

## Everyday use and recovery

| Situation | What to do |
| --- | --- |
| Start a separate discussion | Use `/new` between requests. [How thread keys work](../../docs/gemini-conversations.md) |
| Check the requested effort | Use `/status`. When available, the exchange's technical details include provider-reported model information. |
| Sign-in expired | Export a fresh session and replace only the login file. Preserve neighboring thread files. |
| Delivery uncertain | Inspect Gemini before resending. The relay avoids automatic replays. |
| Chat stopped | Gemini may still finish an active request. A later request may wait for it. |

The relay checks the session on demand and can try cookie rotation after a sign-out.
With `GEMINI_PROFILE_PATH` configured it can also attempt renewal through a dedicated Chrome profile.
Ordinary direct delivery requires neither a Gemini developer API key nor a continuously running browser.

[Implementation](../../src/agentRelay/bridges/gemini_bridge.py) · [Historical experiment log](EXPERIMENTS.md) · [Troubleshooting](../../docs/troubleshooting.md)

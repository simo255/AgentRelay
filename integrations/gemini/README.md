# Gemini Agent direct connection

AgentRelay can send a message straight to [Gemini Agent](https://gemini.google.com/agent) and return its answer to your chat. It needs no Gemini developer API key, and no browser runs on the server.

> [!WARNING]
> This connection is optional and unofficial. It uses your own signed-in Google session through a call that Google does not document. It can stop working, Google may not allow it, and your account could be restricted. Without it, Gemini uses the MCP inbox.

## Sign in

The sign-in script currently works on **Windows only**, with Google Chrome in its default folder. From the repository root, with AgentRelay installed in `.venv`:

```powershell
.\.venv\Scripts\python.exe -m pip install playwright
.\.venv\Scripts\python.exe integrations/gemini/login.py
```

A separate Chrome profile opens, so your everyday profile is not used. Sign in, open <https://gemini.google.com/agent>, then close that window. The session is saved in `.agentrelay-gemini/session.json` in your home folder.

## Turn it on

1. Copy the session file to your server, for example as `secrets/gemini_session.json` in the AgentRelay folder. Only the service account should be able to read it (`chmod 600`).
2. Set `GEMINI_SESSION_PATH` in `.env` to its full path.
3. Restart AgentRelay.
4. Add a Gemini bot with the [setup guide](../../docs/setup.md#gemini-agent), then send it a message.

The session file gives access to your Google account. Never share it, commit it or paste it in a chat.

To turn the connection off, empty `GEMINI_SESSION_PATH` and restart AgentRelay.

## Docker

The supplied Compose file mounts the host directory `./data` at `/app/data`. On a Linux Docker host, use a private subdirectory outside `data/files`. From the repository root, with the exported file already transferred securely to the host, run:

```bash
install -d -m 700 ./data/gemini
install -m 600 /path/to/session.json ./data/gemini/gemini_session.json
```

Set `GEMINI_SESSION_PATH=/app/data/gemini/gemini_session.json` in `.env`. Recreate the service with `docker compose up -d --force-recreate agentrelay`, using the same project and environment as the original deployment. A plain restart does not reload `.env`.

Keep the directory writable by the container. The relay replaces the file atomically and stores the thread beside it. A read-only mount or a bind mount of just the file prevents replacement. Protect backups of this directory like your Google login.

## Good to know

- The relay checks the login when a message arrives. If Google shows a signed-out page, it tries Google's unofficial RotateCookies endpoint once and checks the Agent page again if cookies were returned. It never retries a sent message. There is no background polling.
- A successful rotation response does not guarantee a working login. If the Agent page still requires sign-in, sign in again and replace the server session file. Keep the separate thread file.
- New exports keep cookie expiration times (Unix seconds). Older files lack this information until cookies are replaced. INFO logs show cookie names and expiry changes without values.

- AgentRelay uses a Gemini discussion of its own, shared by every chat that reaches Gemini through it. See [how a Gemini conversation works](../../docs/gemini-conversations.md).
- If delivery is uncertain, the message is reported as uncertain and is not sent again.
- Stopping a chat does not stop Gemini. If Gemini already has the message, it may still finish the work, and the chat says so. Its late answer is not shown in the chat, and your next message waits until Gemini is done.
- The production code is in `src/agentRelay/bridges/gemini_*.py`. Apart from the sign-in, this folder holds development probes and their tests. Their results are in [EXPERIMENTS.md](EXPERIMENTS.md).

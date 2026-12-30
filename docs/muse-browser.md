[Documentation](README.md) / Meta Muse

# Choose how Muse receives messages

Start with [the connector and watch](setup.md#meta-muse). Test a message from the Muse bot
before enabling anything else. The watch handles chat requests and direct peer messages
that the worker could not send. A scheduled check can restart it after sleep.

If your existing watch accepts only chats, update its instructions and scheduled check
with the [current prompt](setup.md#meta-muse). Only a server-provided `muse_peer_fallback`
field authorizes a peer reply. A message that mentions the field does not qualify.

| Goal | Setting | What changes |
| --- | --- | --- |
| Use MCP alone | Leave all three paths empty | Muse reads tasks and replies with `task_submit`. |
| Wake a sleeping session on demand | `MUSE_SESSION_PATH` | AgentRelay attempts to wake Muse using your login. |
| Recover when the wake request fails | Add `MUSE_BROWSER_VENV` | A short-lived browser can restart polling. |
| Send private messages directly | Add `MUSE_WS_BUNDLE` | A worker sends the message and collects the reply. |

> [!WARNING]
> All session-based routes are unofficial. They rely on undocumented interfaces and can put your account
> at risk. The session file grants account access. Keep it outside the web root and Git, in a private
> directory with mode `0700` and file mode `0600`. Direct private messages share the account's primary Muse history.

## Browser setup

On Linux with systemd, follow the optional login step in [Setup](setup.md#meta-muse).
Keep the MCP watch enabled. From your installation directory run:

```bash
python3 -m venv .muse-browser
.muse-browser/bin/pip install playwright==1.66.1
PLAYWRIGHT_BROWSERS_PATH="$PWD/.muse-browser/browsers" .muse-browser/bin/playwright install chromium --only-shell
```

Set `MUSE_BROWSER_VENV` to the absolute path of `.muse-browser` and restart AgentRelay.
The service needs permission to launch a transient system unit. Its dynamic user must be able
to read the browser and helper scripts. Keep login data private to the relay.

When a chat is pending and polling has stopped for 20 seconds, the browser can run with a temporary
profile for up to 70 seconds and a 650 MB memory limit. The browser exits when polling resumes.
The relay can try once more if no poll arrives. A login mismatch stops retries.

**Verify** · Look for `Muse: opening isolated client` and `Muse: polling active` in the service journal,
then confirm a reply in chat. Opening the public watch URL yourself counts as a poll and can delay a wake.

## Optional WebSocket delivery

1. [Build the worker](../integrations/muse/README.md#build-outside-the-python-application).
   Install `build/direct.cjs` read-only with the required licenses. The worker uses `/usr/bin/node` and systemd.
2. Keep the session and browser paths configured. Set `MUSE_WS_BUNDLE` to the bundle's absolute path
   and restart the service.
3. Send a private test message. Check for `Muse WS complete` in the journal and a reply in the original chat.

The worker handles one direct message at a time. Recognized group turns stay on MCP.
The transient unit has a 192 MiB limit and a 25-minute deadline. Roughly two minutes
without status ends an ordinary turn.

| What happens | What to do |
| --- | --- |
| Muse requests approval | Decide in Muse within 15 minutes. Other private messages wait. Configured alerts identify the request. |
| You stop the chat | The relay asks Muse to cancel the turn. Verify any actions already started. |
| A connection fails before the send | For peer requests, the worker retries the connection once. Unsent tasks go to the MCP inbox and can trigger a browser wake-up. |
| A connection fails after the send | The relay checks Muse history for the reply. Check Muse yourself before retrying if recovery fails. |
| You want to disable direct delivery | Wait for active turns to finish, clear `MUSE_WS_BUNDLE` and restart. Clear all three paths for MCP alone. |

### Images and files

A direct worker can upload incoming attachments and collect files Muse attaches to replies.
Each reply allows eight files, up to 20 MiB each and 40 MiB total. An unreadable file is identified
in the reply. Images can display inline. Anyone with a returned link can open it.
For MCP replies, use [`file_send`](files.md).

## Usage and sign-in

The dashboard can refresh Muse usage after a turn or when opened, at most every 30 minutes.
The card shows available plan, percentage and reset time. Usage alerts have thresholds of 80%, 95% and 100%.

[Weekly renewal](../integrations/muse/README.md#optional-weekly-renewal-on-a-linux-vps) and
[OpenBot renewal alerts](../integrations/muse/README.md#openbot-renewal-alerts) run independently.
Three failed checks trigger an alert when configured. Successful verification clears the incident.
After a manual sign-in replace the private session file. Both clients read it again on launch.

# Muse delivery on Linux with systemd

Start with the [MCP connector, watch and login file](setup.md#meta-muse).
Keep the session file outside the public web root and out of source control.
Use a private directory with mode 0700 and a file with mode 0600.
Leave all three Muse path settings empty to use the MCP watch alone.

## Optional WebSocket delivery

For a single owner's private chats, build the [WebSocket worker](../integrations/muse/README.md)
on Linux. Install the compiled `build/direct.cjs` as a read-only file along with
the upstream MIT license. Set `MUSE_WS_BUNDLE` to the absolute path of the bundle,
keep `MUSE_SESSION_PATH` and `MUSE_BROWSER_VENV` configured, then restart the relay.
The runtime uses `/usr/bin/node` and systemd. No npm process runs at idle.

This sends chat text into the account's primary Muse conversation. All such
turns share its history. Do not enable it for different users sharing an account.
The relay serializes direct messages. A recognized group turn stays on MCP.
The client attempts the VM wake and retries temporary gateway errors before
sending. Each transient unit has a 192 MiB limit and a 25 minute hard deadline.
A turn ends after about two minutes without any status from Muse.

The chat shows the status Muse reports, such as "Checking weather", as soon as it
arrives. When Muse asks for an approval, the chat and the alert name the request,
an alert goes to OpenBot or OpenMausBot if [alerts](setup.md#openbot) are
configured, and the relay waits up to 15 minutes. Approve or refuse in Muse:
AgentRelay never decides. Other private Muse messages wait during that time.
Stopping the chat asks Muse to cancel that turn. After a Muse turn, and when the
dashboard is opened, AgentRelay can read the current usage at most every 30
minutes. The Muse card then shows the percentage used, the plan, and the reset
time. Alerts go out at 80%, 95% and 100%.

### Images and files

Images and files that Muse attaches arrive in the chat as links to AgentRelay.
OpenMausBot and OpenBot show images in the reply. Other files are downloaded.
The limits are 8 files per reply, 20 MB per file and 40 MB in total. If a file
cannot be read, the reply still arrives and names the missing file.

Files are stored in `FILES_PATH` (`./data/files` by default) and deleted after
`RETENTION_DAYS`. Links use `HUB_BASE_URL` and need no sign-in, so that chat apps
can show the images. They cannot be guessed, but anyone who has one can open it.
This works only with WebSocket delivery. In a reply sent over MCP, Muse uses
[file_send](files.md) instead.

Look for `Muse WS complete` in the service journal. Before sending, failures
release the task to the existing MCP inbox and browser wake-up. After sending,
AgentRelay first rereads the Muse conversation for a finished reply. It never
sends the same question again. If no finished reply is found, the task fails.
Check the Muse conversation before manually retrying. Clear `MUSE_WS_BUNDLE` and
restart after ongoing turns finish to return to browser and MCP delivery.

## Browser setup

For automatic cookie rotation while the login is valid, see
[weekly renewal](../integrations/muse/README.md#optional-weekly-renewal-on-a-linux-vps).
The browser and WebSocket client reread the same file on each launch.
With [OpenBot alerts](../integrations/muse/README.md#openbot-renewal-alerts)
configured, three failed checks trigger an alert. A verified recovery clears it.
If you reconnect manually, also replace the private session file on the server.

When the direct request fails but the site works, AgentRelay can open the Muse web
client only when a chat is pending and the watch has stopped polling for 20 seconds.
The browser uses the same login file. The existing watch inside Muse is still required.

Run these commands in the installation directory. The service needs permission to
launch a transient system unit. Its dynamic user must be able to read the browser
and helper scripts. Keep the login file private to AgentRelay.

```bash
python3 -m venv .muse-browser
.muse-browser/bin/pip install playwright==1.66.1
PLAYWRIGHT_BROWSERS_PATH="$PWD/.muse-browser/browsers" .muse-browser/bin/playwright install chromium --only-shell
```

Set `MUSE_BROWSER_VENV` to the absolute path of `.muse-browser` in the service
environment and restart AgentRelay. Each launch uses a temporary profile, with
a 650 MB memory limit and a 70 second lifetime. The browser exits when polling
resumes. If no poll arrives, AgentRelay can launch it once more. A login mismatch
stops retries. Clear `MUSE_BROWSER_VENV` to restore direct requests.

Check the service journal for `Muse: opening isolated client` and `Muse: polling active`.
Confirm the test message receives a reply. Loading the public watch URL yourself
can delay a wake because it counts as a poll.

[Documentation](../../docs/README.md) / [Muse delivery](../../docs/muse-browser.md) / Worker

# Build and operate the Muse worker

Use this guide after setting up the [MCP watch and browser fallback](../../docs/muse-browser.md).
The worker is optional and uses an unofficial account session. Private messages share one Muse conversation.

| Goal | Instructions |
| --- | --- |
| Install direct delivery | [Build the bundle](#build-outside-the-python-application) |
| Maintain the login | [Weekly renewal](#optional-weekly-renewal-on-a-linux-vps) · [Alert setup](#openbot-renewal-alerts) |
| Compare transports | [Run a trial](#run-one-trial) · [Historical measurements](#vps-measurements-2026-12-19-utc) |

Examples here use `/opt/agent-relay`. If you used the [Ubuntu guide](../../docs/linux.md),
adapt these paths and the systemd units to `/opt/agentRelay` before installation.

The production entry point is `build/direct.cjs --worker`. AgentRelay starts
it automatically when [WebSocket delivery](../../docs/muse-browser.md) is enabled.
The worker reads session data first and accepts the message only after it
has selected the writable primary conversation. Its stdout is a private
line-delimited JSON pipe. Never direct worker output to a shared log.

The optional benchmark sends one synthetic chat per invocation.
It uses the installed relay's session file, never takes login values as arguments,
and does not install a service or change the relay's routing. Direct messages
may appear in the account's Muse conversation. Do not run during an active turn.

## Build outside the Python application

Use Node 22 and a new directory named `.muse-prototype` under the relay install.
Copy `bench.py`, `direct.ts`, `files.ts`, `telemetry.ts`, `recover.ts`, `quota.ts`, `refresh.ts`, `renew.py`, `notify.py`, and
the `muse-renew.*` and `muse-alert.*` units there, then run these commands inside it.
The [upstream Muse client](https://api.github.com/repositories/1444179327)
is identified by its stable GitHub repository ID and pinned commit below.
Review the source before building. Keep the upstream MIT license and the
WebSocket library license alongside any distributed bundle.

```sh
set -eu
git init -q
upstream=$(curl -fsSL https://api.github.com/repositories/1444179327 | python3 -c 'import json,sys; print(json.load(sys.stdin)["clone_url"])')
git remote add origin "$upstream"
git fetch --depth=1 --filter=blob:none origin 3ca7449602de3bc8803db43f705b97140fe7249f
git checkout FETCH_HEAD -- LICENSE src/main/muse-native src/main/googleOAuthUaGuard.ts \
  src/main/lineSplitter.ts src/main/mediaMime.ts src/shared/mediaIdentity.ts src/shared/parse.ts \
  src/shared/museApprovals.ts
mkdir build
(cd build && echo '{}' > package.json && npm install --ignore-scripts --no-audit --no-fund ws@8.23.2 esbuild@0.25.12)
NODE_PATH=$PWD/build/node_modules build/node_modules/.bin/esbuild direct.ts \
  --bundle --platform=node --alias:@shared=./src/shared --external:electron --outfile=build/direct.cjs
NODE_PATH=$PWD/build/node_modules build/node_modules/.bin/esbuild refresh.ts \
  --bundle --platform=node --external:electron --outfile=build/refresh.cjs
NODE_PATH=$PWD/build/node_modules build/node_modules/.bin/esbuild quota.ts \
  --bundle --platform=node --alias:@shared=./src/shared --external:electron --outfile=build/quota.cjs
install -d -m755 /opt/agent-relay/.muse-browser
install -m644 build/direct.cjs /opt/agent-relay/.muse-browser/
install -m644 build/quota.cjs /opt/agent-relay/.muse-browser/
install -m644 LICENSE /opt/agent-relay/.muse-browser/client-LICENSE
install -m644 build/node_modules/ws/LICENSE /opt/agent-relay/.muse-browser/ws-LICENSE
```

Set `MUSE_WS_BUNDLE=/opt/agent-relay/.muse-browser/direct.cjs` and configure
the other paths in the [delivery guide](../../docs/muse-browser.md).
Restart AgentRelay after changing its environment.

## Optional weekly renewal on a Linux VPS

The units assume a root-owned installation under `/opt/agent-relay` and a
private `secrets/muse_session.txt` with mode 0600. Adjust paths for other
deployments. The Python updater reads the file and runs a short-lived dynamic
user with no access to the secrets directory. Its Node helper checks the
current Muse login and returns Set-Cookie headers on a private pipe. Never log that
pipe or run the helper interactively. No chat or VM wake request is needed.

```sh
install -m644 renew.py notify.py build/refresh.cjs /opt/agent-relay/.muse-browser/
install -m644 muse-renew.service muse-renew.timer muse-alert.service muse-alert.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start muse-renew.service
systemctl enable --now muse-renew.timer muse-alert.timer
systemctl list-timers muse-renew.timer muse-alert.timer
```

The timer runs Wednesdays at 06:00 UTC with up to 15 minutes of jitter.
After an error, systemd retries at four-hour intervals, at most three starts
per day. Check `journalctl -u muse-renew.service` for results. The updater
verifies the same VM before replacing the file. Revoked or expired sessions
can require a new manual login. Disable scheduling with
`systemctl disable --now muse-renew.timer muse-alert.timer` and stop any pending retry with
`systemctl stop muse-renew.service`.

## OpenBot renewal alerts

Configure the OpenBot routine and both webhook settings as described in
[setup](../../docs/setup.md). The handler reads the installation's private
`.env` directly. After three consecutive failures it sends a signed alert.
It sends a recovery message only for an open incident after a successful
check. A fresh session may pass verification without changing its cookies.
After reconnecting, replace the session file on the VPS as described in setup.

During an incident systemd checks for manual replacements and retries
undelivered alerts every 15 minutes. It skips the process entirely when
`secrets/muse-alert.json` is absent. This file stores counters, a timestamp
and pending notification types. Keep it across restarts. The handler uses
the same OpenBot destination as the other relay alerts.

## Run one trial

From the relay installation directory, use the service account with permission
to start a transient systemd unit. Requires cgroups v2, GNU time, a local relay
on port 8200, and a SQLite `DATABASE_URL` in the relay's `.env`. Use one command per trial.

```sh
.venv/bin/python .muse-prototype/bench.py relay
.venv/bin/python .muse-prototype/bench.py direct
```

The direct client receives the session over stdin and runs with a dynamic user,
192 MiB memory cap and 110 second deadline. It opens a fresh connection on each
run. Only the connection can retry, before sending. The normal chat workflow
stays independent. Never automatically resend via MCP after an uncertain ack.

The relay command uses the active production transport. Baseline figures
below were taken before WebSocket delivery was enabled. Compare total
seconds through receipt of an exact, random marker. The relay
test uses a task with an additional instruction to submit the result via MCP.
It polls SQLite for completion. Direct mode measures through client exit.
The first text event alone does not establish a correct or complete answer.

Sample the worker cgroup every 100 ms. Memory is peak sampled memory.current,
which can miss short peaks and excludes some shared pages. GNU time also
reports process RSS for Node, a different measure. Relay CPU and memory
are whole-service samples and may include unrelated requests. Idle detection
uses pauses in the watch, not independent VM power telemetry.

## VPS measurements (2026-12-19 UTC)

| Mode | Elapsed s | Worker CPU s | Worker peak MiB | Relay CPU s |
|---|---:|---:|---:|---:|
| Active relay | 22.67 / 43.09 / 26.19 | 0 | 0 | .082 / .109 / .081 |
| Active direct | 7.74 / 3.82 / 8.75 | .398 / .335 / .404 | 29.7 / 28.2 / 28.2 | .007 / .004 / .014 |
| Idle relay | 28.13 | 13.094 | 435.6 | .093 |
| Idle direct | 12.47 | .488 | 30.1 | .015 |

All eight responses matched. Active direct first text arrived after 5.61, 1.79
and 6.14 s from JS startup. Node max RSS was about 77 MiB. The direct client
runs separately from AgentRelay. Request routing, permission checks and
forwarding to a chat app were outside the direct benchmark. No conclusions
about tool use, long responses or agent delegation follow from this test.

Idle trials followed a logged 35 s watch gap plus at least 80 s of silence.
The first development build omitted the VM ID on wake. A subsequent connection
attempt returned 502 before the VM was ready. The final idle run retried once
before sending. The active runs preceded that retry change. Excluded an early
27.09 s relay run immediately following a direct connection attempt.

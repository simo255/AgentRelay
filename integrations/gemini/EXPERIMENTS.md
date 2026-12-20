# Gemini Agent experiments

These are dated notes from the experiments that came before the current connection. Some statements, such as "inbox-only" routing, were true then and are not true now. To connect Gemini, read [README.md](README.md).

## Browser wake-up probe

This is a single-use local experiment. It sends one public research question to the signed-in Agent conversation, which keeps the message in its history. It does not connect to a production queue. No Gemini developer API key is needed.

Use a project Python environment with AgentRelay installed, aiohttp 3.14.5, Node 22, Playwright and Chrome. From the repository root, run:

```powershell
.\.venv\Scripts\python.exe -m pip install aiohttp==3.14.5
npm install --prefix integrations/gemini --no-save --no-package-lock playwright
.\.venv\Scripts\python.exe integrations/gemini/probe.py
```

In a second terminal, within 180 seconds, substitute the printed one-time local URL:

```powershell
node integrations/gemini/worker.cjs "http://127.0.0.1:PORT/ONE_TIME_PATH" "$HOME\.agentrelay-gemini-probe"
```

Use only the URL printed by your own probe. The dedicated browser profile holds sign-in data. Keep it private and outside the repository. On first launch sign in and open the Agent tab within two minutes. If Google blocks sign-in or redirects to regular chat, stop. Do not copy cookies or grant additional permissions. The worker never approves prompts.

The browser waits for the relay. Two seconds after connection the real router assigns a synthetic task from mausbot to gemini in temporary SQLite. The bridge releases the waiting request. The browser verifies the exact Agent URL, heading, activity control and log, sends once and waits for the random tag. The relay validates the headings and reads the final status back. Only a completed result in the Python terminal counts. Check the Agent thread before retrying a timeout.

Run the mocked guard tests with `node integrations/gemini/worker.test.cjs`. The live experiment used signed-in Chrome through Codex browser controls. Standalone Playwright profile sign-in and unattended VPS delivery remain unverified. There is no persistent listener, automatic approval or regular chat fallback.

## Separate cloud wake experiment (2026-12-19, Toronto time)

A one-time [Agent schedule](https://support.google.com/gemini/answer/19051148?hl=en) requested a read-only AgentRelay task_list check. The dedicated /agent conversation, Agent heading, activity control and log were verified. All Gemini tabs were closed before assignment. Other desktop browser processes were left alone. No browser worker ran on the relay and no Gemini developer API was used.

- 17:27:25 — A fresh challenge was assigned with wake_target enabled. Delivery was mcp_inbox, queued. The schedule did not contain the answer.
- 17:29 — The Agent activity panel recorded the scheduled lookup. Its response was TOOL UNAVAILABLE.
- 17:30 — The Agent tab was reopened. The relay still showed no new Gemini contact. The test task was cancelled and zero pending Gemini tasks were verified.

This confirms execution of a cloud timer with the Agent tab closed. The challenge was never retrieved. No Gemini event subscription was found on the relay. Do not label this transport push-capable or mark a task delivered based on a timer alone.

## Live remote-computer listener (2026-12-19, UTC)

The one-shot [watch probe](watch_probe.py) tests an already-running listener. The real /agent conversation started a bounded Python command on its remote computer. Google requested approval for that command. It checked a temporary relay file every three seconds for up to two minutes. The relay waited 45 seconds after the first read, created one synthetic inbox task and independently published its random challenge to the file. An ordinary inbox assignment alone does not publish the file.

| UTC | Observation |
| --- | --- |
| 22:35:50.802 | Zero Gemini tabs observed after setup |
| 22:36:35.687 | Relay published a new random challenge |
| 22:36:37.040 | Remote script reported detection |
| 22:36:37.288 | Relay observed the reversed-code file read |
| 22:36:37.315 | Remote script reported HTTP 200 and ACK |

The two clocks are independent. Server-observed latency was 1.60 seconds. This measures script delivery only. The Agent conversation subsequently reported both matching values. The test did not start a fresh model turn from sleep, submit an MCP response or establish a durable subscription. The relay cancelled the synthetic task and removed the temporary directory.

For a retest, run the script on the relay host with the public HTTPS base URL as its sole argument. Use only synthetic data. The test uses filesystem access times and requires relatime or strictatime. In Agent, ask the remote computer to GET the printed URL with a fresh timestamp query every three seconds, without redirects. Wait on WAIT. On exactly ten lowercase hexadecimal characters, reverse them and fetch the sibling file named after that reversed value with extension .txt once. Stop after 120 seconds or the first acknowledgement. Check both the Agent report and server receipt. A file read alone cannot identify a client.

## Persistence and autonomous response test (2026-12-19)

[persistence_probe.py](persistence_probe.py) starts a seven-minute connection window. After a first read it publishes a PING at 55 seconds and a separate ASK at 12 minutes. Only a valid PING receipt advances the experiment. The listener should acknowledge ASK and exit. A separate Agent step must fetch the previously unseen riddle and choose an answer. Confirm the Agent transcript and the correct receipt together. The server cannot prove which process made a GET. Active polling may keep a VM awake, so even a successful run would require independent evidence of suspension to establish a cold wake.

In the live run the first background jobs ended without output. The Agent activity panel showed no recorded steps for the new background task. A simpler connectivity request showed code execution in progress, then Gemini reported a non-retryable command permission error. No successful listener startup was observed. This did not establish a process lifetime or autonomous reasoning.

The [WeChat bridge](https://github.com/zealxz/gemini-agent-wechat/blob/main/AGENTS.md) uses a bounded watch. Its [benchmark](https://github.com/zealxz/gemini-agent-wechat/blob/main/docs/PLATFORM_BENCHMARK.md) reports file persistence after restart. The bridge has no implemented inbound wake hook.

## Experimental direct HTTP worker

[direct.py](direct.py) It uses the unofficial Gemini web transport, which can change independently of the developer API. It leaves model and thinking settings unspecified.

Run the offline tests with `python -m pytest -q integrations/gemini/test_direct.py`. Running `python integrations/gemini/direct.py` alone only checks the public route and exits without sending. A 200 response can be a sign-in shell.

Sign in once with a dedicated Chrome profile. The daily browser is never read. From `integrations/gemini`, install Playwright in the project venv, then run `python login.py`. A normal Chrome window opens because Google blocks sign-in in automated browsers. Sign in yourself, stay on `https://gemini.google.com/agent`, then close that window. Do not paste a password, cookie or token. The session is stored in `~/.agentrelay-gemini/session.json`. After it is saved, run `python direct.py --provider session`. The worker never launches a browser. It makes one attempt and does not resend after an ambiguous result.

A returned marker is only a candidate. Check the exact new prompt and marker in the existing /agent conversation after the test. Confirm the Agent was idle before the request and no browser worker, listener or schedule handled delivery. This can demonstrate a new turn from idle. A cold VM start requires separate suspension evidence. No production routing is enabled.

## Live direct wake-up (2026-12-19)

After a dedicated normal-Chrome sign-in, the session was saved and every dedicated Chrome process was closed. `python integrations/gemini/direct.py --provider session` then sent one marker with no Gemini developer API. The HTTP turn completed in 7.828 seconds and returned `AR-0ffcbd425f1b055a`. A later check of `https://gemini.google.com/agent` found that marker in the Agent log. This shows a new Agent turn from idle without a running browser. It does not independently prove that Google had suspended the Agent VM.

## Full retest (2026-12-19)

Local automated checks: 233 repository tests passed, 6 skipped; 21 Gemini transport tests passed; 5 browser-guard tests passed. A local live marker `AR-05d205f7aebe0fc2` returned in 5.719 seconds and appeared in the `/agent` log.

The live VPS relay stayed healthy: service active, `/health` 200, public HTTPS 200, unauthenticated `/mcp` 401, zero pending Gemini tasks. The same session then woke Gemini Agent from the VPS with no browser and no Gemini API. Marker `AR-59ce0777e38124e0` returned in 9.048 seconds and appeared in the Agent log. An agentic VPS task opened `https://example.com/` in the remote browser and later posted `AR-VPS-WEB Example Domain`. The HTTP worker returned the intermediate sentence `Checking example.com now to get the main heading.` before that final line, so agentic completion is not yet reliable on the stream alone. Production routing is still inbox-only. The temporary VPS session file was removed after the test.

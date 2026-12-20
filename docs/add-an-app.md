# Add a chat app or an agent

AgentRelay connects two kinds of things:

- A **chat app** is where you write, such as OpenMausBot or OpenBot.
- An **agent** answers, such as Dots, Muse or Gemini.

Each is defined once. The rest of the code reads those definitions.

## Chat app

Any app that can start a custom ACP agent already works with `agentRelay-acp`. Without the steps below, its messages appear under the name OpenMausBot.

1. Add a `ChatApp` to `OTHER_APPS` in `src/agentRelay/core/apps.py`. `client_name` is the name the app sends in `clientInfo` when it starts the gateway.
2. Create `src/agentRelay/acp/<app>.py` with a subclass of `ChatAppAdapter`, and add it to `ADAPTERS` in `src/agentRelay/acp/apps.py`.

The app then has its own name and dashboard card. Override only the adapter methods it needs:

| Method | Use it when |
| --- | --- |
| `is_context` | The app sends its own instructions as separate text blocks |
| `strip` | The app adds text around the message |
| `connect` | Agents may contact the other bots of the app |

`connect` returns an object that follows `ChatTools`. If the app runs on another computer, copy the WebSocket approach in `acp/openbot.py`. Accept only a server you can identify, and never send its token to AgentRelay.

To send alerts to the app, add an object with `url` and `send_alert` to `alert_channels` in `src/agentRelay/main.py`.

Update both the server and the gateway: an older server refuses messages from an app it does not know.

## Agent

1. Add an `AgentSpec` to `AGENTS` in `src/agentRelay/core/agents.py`.
2. Give it a bridge in `src/agentRelay/main.py`. `InboxBridge` is enough for an agent that checks its own messages.

## Check it

`tests/test_chat_apps.py` adds a made-up app and sends a message through it. Copy it for yours, then run `pytest` and `ruff check src tests`.

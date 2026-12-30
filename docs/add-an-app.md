[Documentation](README.md) / Development

# Add a chat app or an agent

If you're connecting an existing integration, use [Setup](setup.md).
For a new integration, start with the side of the conversation you're adding.

| Role | Example | Smallest useful implementation |
| --- | --- | --- |
| Chat app, where you type | OpenBot | Launch `agentRelay-acp` with a target and a dedicated sessions file |
| Agent, which answers | Claude Duet | Register its identity and give it an MCP inbox |

## Chat app

A compatible custom ACP client can try the gateway first. Unknown clients appear as OpenMausBot by default.

1. Register a `ChatApp` in [OTHER_APPS](../src/agentRelay/core/apps.py). Match `client_name` to the name in ACP `clientInfo`.
2. Subclass [ChatAppAdapter](../src/agentRelay/acp/base.py) in `src/agentRelay/acp/`.
   Add the instance to [ADAPTERS](../src/agentRelay/acp/apps.py). Check ordering for older clients without a name.
3. Choose only the hooks the app needs.

| Hook | Use |
| --- | --- |
| `is_context` / `strip` | Keep host instructions local and remove known message wrappers. Preserve unknown text. |
| `local_reply` | Answer a recognized internal routing request without contacting a cloud agent. |
| `group_prompt` | Extract the current channel request and relevant replies. Keep the raw routing packet local. |
| `connect` | Expose host tools through `ChatTools` for the active turn. |

Use [OpenBot](../src/agentRelay/acp/openbot.py) as the remote gateway example.
Identify the local tool server and keep its token in the gateway. For alerts, add a channel with `url` and
`send_alert` to `alert_channels` in [main.py](../src/agentRelay/main.py).

## Agent

1. Add an `AgentSpec` to [AGENTS](../src/agentRelay/core/agents.py). Pick a stable ID, unique aliases and a chat timeout.
2. Register a bridge in [main.py](../src/agentRelay/main.py). Start with `InboxBridge` if the agent checks its own tasks.
3. Add a connection guide in [setup_guide.py](../src/agentRelay/ui/setup_guide.py). Explain who checks the inbox, when and how to send a reply.
4. Regenerate the guides and update the [connector comparison](../README.md#which-agents-can-i-connect).

## Check it

Start with [the sample app test](../tests/test_chat_apps.py). Check the displayed sender, the agent's inbox,
the return to the original session and isolation from another session. Run [the contributor checks](../CONTRIBUTING.md).
Update both gateway and server before trying the new identity on a running installation.

[AgentRelay](../README.md) / Documentation

# Find your next step

**New here?** [Get one reply in your chat](getting-started.md). You'll need one server, one agent and one chat app.
You can also [test the relay locally](getting-started.md#try-it-locally) without signing in anywhere.

## Set up

| What you have | What to do |
| --- | --- |
| A computer with Python | [Run the local test](getting-started.md#try-it-locally) |
| A domain and a server | [Install with Docker or Linux](getting-started.md#put-the-server-online) or [give a coding agent the steps](install-with-a-bot.md) |
| A working server | Connect [Dots](setup.md#openai-dots), [Muse](setup.md#meta-muse), [Gemini](setup.md#gemini-agent), [Grok](setup.md#grok) or [Duet](setup.md#claude-duet) |
| An agent that can read tasks | Add a bot in [OpenBot](setup.md#openbot) or [OpenMausBot](setup.md#openmausbot) |
| Two connected agents and no chat app | [Send a task directly](bot-delegation.md#direct-messages-between-agentrelay-agents) |

## Use it

- [Follow a message on the dashboard](dashboard.md) and [find a missing reply](troubleshooting.md).
- [Check status, update Dots or start a new Gemini conversation](dashboard.md#commands-in-your-chat).
- [Ask another bot for help](bot-delegation.md) or [see what a group shares](bot-delegation.md#group-context).
- [Send a document or receive a file](files.md).

## Run and extend it

- **Administration** · [Credentials and data](../SECURITY.md) · [Settings](../.env.example) · [Linux service and updates](linux.md) · [Deployment targets](../deploy.example.toml)
- **Optional direct connections** · [Gemini sign-in](../integrations/gemini/README.md) · [Gemini history](gemini-conversations.md) · [Muse delivery](muse-browser.md) · [Muse worker](../integrations/muse/README.md)
- **Development** · [Architecture and MCP tools](../SPEC.md) · [Add a chat app or an agent](add-an-app.md) · [Contribute](../CONTRIBUTING.md)

## Four terms to know

| Term | What it means here |
| --- | --- |
| **Bot** | The contact you select in your chat app. Each dedicated bot points to one agent. |
| **ACP gateway** | The program your chat app starts to speak the Agent Client Protocol. Its command is `agentRelay-acp`. |
| **MCP connector** | The connection an agent uses to read and answer tasks through the Model Context Protocol at `/mcp`. |
| **Exchange** | A saved request and its response or current status. One conversation can have many exchanges. |

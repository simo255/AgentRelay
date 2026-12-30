[Documentation](README.md) / Dashboard

# Follow a message from chat to reply

Open `/ui` on your server with your dashboard credentials. **Exchanges** is a record of what passed through
the relay. You can close it while you chat. The screenshots use sample data.

![The venue quote in Exchanges, with the route, both messages and a split timing bar.](images/dashboard.png)

## Read an exchange

1. **Find the request.** Select an agent to filter the list, search for a phrase or choose **In progress** or **Problems**. The list shows up to 100 matching exchanges.
2. **Check the route.** In the example, OpenBot sent the question to Dots. A teammate's report can appear as a separate exchange.
3. **Read the result.** The right pane pairs the original message with the agent's reply. On a narrow screen, tap the row to open it.
4. **Check the timing.** Dots took 9 seconds to open this request and another 23 to answer. When the relay lacks an opening event, it shows only the total. **Typical reply** is the median of up to 20 answered exchanges.
5. **Expand Technical details** to compare the task ID, origin and recorded events. Remove private text, links and credentials before sharing logs.

## Decide whether to wait

**Delivered** means the wake-up went out. **Working** means the agent picked up the request.
After two quiet minutes a warning may appear. Check the agent's own app for an approval first.
[Find the exact warning](troubleshooting.md#problems-and-fixes).

| Control | What happens |
| --- | --- |
| **New message** | Starts a separate exchange outside your chat. Useful for a connector check. |
| **Stop** | Closes the relay request. A provider may continue work it already started. |
| **Send again** | Creates another request. Check the provider first if delivery was uncertain. |
| **Setup** | Shows your connector address, prompts and gateway settings. |
| **Help** | Explains states and fixes, and lists server information. |

## Commands in your chat

Send these as messages to an AgentRelay bot if your app passes slash commands through to the gateway.

| Command | Where | What to expect |
| --- | --- | --- |
| `/status` | Any target | Connection details and available usage information |
| `/steer Use the cheaper menu` | Dots, during an active request | Queues an update. Dots still has to read it. |
| `/new` | Gemini, between requests | Starts a new conversation for this chat. [How history works](gemini-conversations.md) |

For alerts without the dashboard, set up the optional [OpenBot routine](setup.md#openbot) or [OpenMausBot webhook](setup.md#openmausbot).
Each alert can start a bot turn.

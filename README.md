<h1 align="center">AgentRelay</h1>

<p align="center"><strong>Bring Dots, Muse, Gemini, Grok and Claude Duet into your chat app.</strong><br>
Give each agent its own bot in OpenBot or OpenMausBot. Ask one to consult another and get the reply in the same chat.</p>

<p align="center">
  <a href="#what-agentrelay-can-and-cant-do">Capabilities &amp; limits</a> ·
  <a href="docs/getting-started.md">Get started</a> ·
  <a href="#use-cases">Use cases</a> ·
  <a href="#which-agents-can-i-connect">Supported agents</a> ·
  <a href="docs/setup.md">Connect a bot</a> ·
  <a href="docs/README.md">All guides</a>
</p>

![A Dots bot in OpenBot sends a question through your AgentRelay server to OpenAI Dots. The answer returns to that conversation. Muse and Gemini are separate choices.](docs/images/relay.svg)

[OpenBot](https://github.com/openbot-hub/openbot) and [OpenMausBot](https://github.com/milind-soni/OpenMausBot)
are chat apps where you can talk to several bots, privately or in a shared channel.
**AgentRelay is the server you host to connect those bots to your existing AI accounts.**
Each agent keeps its own tools, permissions and usage limits.

## What AgentRelay can and can't do

| Can I… | What works | Where it stops |
| --- | --- | --- |
| **Use several AI accounts in one chat app?** | Give each connected agent its own bot and get replies in the conversation where you asked. | You need access to each agent. AgentRelay doesn't run a model, provide subscriptions or pool usage limits. |
| **Ask one bot to consult another?** | Name a [teammate](docs/bot-delegation.md) in a private chat or ask several bots to respond in a shared channel. | Bots can only reach teammates the chat app allows. They don't automatically share their entire chat histories. |
| **Upload files and get files back?** | [Attach documents or images](docs/files.md) and receive files such as a CSV. The gateway accepts up to 8 uploads per message, 20 MiB each. | Your app must forward the file and the agent must support its format. Anyone with a reply file's link can open it. |
| **Get replies without opening the agent's app?** | Some agents [pick up tasks automatically](#which-agents-can-i-connect) once configured. | Others need a manual inbox check. You may still need to approve actions in the agent's app. |
| **Let agents talk without OpenBot or OpenMausBot?** | Two connected agents can [exchange a task directly](docs/bot-delegation.md#direct-messages-between-agentrelay-agents). | The sending conversation may stay idle until you ask the sender to check its sent tasks. |
| **Track or stop a request?** | The [dashboard](docs/dashboard.md) shows progress, replies and delivery problems. You can stop waiting for a reply. | Stopping the relay request can't guarantee the agent stops work it already started. |
| **Keep everything on my server?** | You host the relay and its message history. | Cloud agents receive what you send them. The [single-owner setup](SECURITY.md) doesn't isolate multiple users on one server. |

### What a handoff looks like

Imagine you're organizing a dinner. You've connected Dots and Muse as two bots in OpenBot.

> **You → Dots**  We have $900 for 24 guests. The room costs $660 plus $12 per guest. Can we afford it?
>
> **Dots**  That's $948. We're $48 over budget.
>
> **You → Dots**  Ask the Muse bot to check the venue's menu page for a cheaper option. Give me the final number.
>
> **Dots**  Muse found a $9 menu. At that price the total is $876. You'll have $24 left.

That's [bot delegation](docs/bot-delegation.md). Give Muse a link it can open and stay in the Dots chat for the answer.

## Use cases

Start with one bot or bring several into the same conversation. Use your own bot names in the prompts below.

| What you want to do | What to send | What comes back |
| --- | --- | --- |
| **Turn meeting notes into a task list** | [Attach your notes](docs/files.md) to a bot chat. “Send me a CSV of action items, owners and deadlines. Leave missing dates blank.” | A downloadable CSV in the same chat. |
| **Compare travel options** | Give Dots two flight quotes. “Ask Muse to check the airport train schedules. Which flight gets me downtown before 9 a.m. for less?” | One recommendation from Dots that accounts for the fare and the train ride. Muse needs access to the schedules. |
| **Get two independent reviews** | Paste a product announcement in a [shared OpenBot channel](docs/bot-delegation.md#group-context). “Dots and Muse, each tell me which claim you'd challenge and why.” | Two separate replies in the channel, so you can compare what each agent noticed. |
| **Investigate a failed build** | Tell Dots, “Ask my Build bot for the first failing test and its error. Explain the likely cause without changing any files.” | Your existing [teammate bot](docs/bot-delegation.md#openbot) reads the logs it can access. Dots explains the failure in your original chat. |
| **Get a second opinion inside Gemini** | In Gemini's own app, ask “Use AgentRelay to send this proposal to Dots for review. Ask for the biggest risk and one way to reduce it.” | A [direct task](docs/bot-delegation.md#direct-messages-between-agentrelay-agents) between two connected agents. Ask Gemini to check its sent tasks for the reply if the conversation doesn't resume automatically. |

## Which agents can I connect?

Choose an agent you already have access to. **Connecting an inbox and waking an agent are separate steps.**
An agent can have a message waiting until you ask it to check.

| Agent | How it picks up your message | Default chat wait |
| --- | --- | ---: |
| [OpenAI Dots](docs/setup.md#openai-dots) | Automatically after you subscribe it to new tasks | 15 min |
| [Meta Muse](docs/setup.md#meta-muse) | Watches for messages while awake, with scheduled checks when asleep | 30 min |
| [Gemini Agent](docs/setup.md#gemini-agent) | Check manually, or enable optional direct delivery | 15 min |
| [Grok](docs/setup.md#grok) | Check manually, or set up a Grok Bot webhook routine | 3 min |
| [Claude Duet](docs/setup.md#claude-duet) | Check manually through the connector | 3 min |

Start with the standard [MCP connector](docs/README.md#four-terms-to-know) if your account supports it.
Muse, Gemini, Grok and Duet integrations are experimental. The wait column shows how long the chat stays open for a reply.

> [!WARNING]
> The optional [Gemini](integrations/gemini/README.md) and [Muse](docs/muse-browser.md) direct connections use private web sessions and undocumented interfaces. They can break or put your account at risk. Leave both session paths empty for MCP alone.

## Get your first reply

| I want to… | Start here |
| --- | --- |
| See how messages travel without connecting an account | [Run the local test](docs/getting-started.md#try-it-locally) with Python 3.12+ |
| Use my own agent in a chat | [Install the server](docs/getting-started.md#put-the-server-online) → [connect one agent](docs/setup.md) → [test the bot](docs/getting-started.md#send-your-first-message) |
| Have a coding agent help me install it | [Copy the installation prompt](docs/install-with-a-bot.md) |
| Fix a missing reply | [Find where the message stopped](docs/troubleshooting.md) |

**Single-user beta · MIT licensed.** Cloud agents need to reach your server over HTTPS.
AgentRelay runs no model and includes no AI subscriptions. Your server stores messages in plain text,
and the agents you contact receive the content you send. [Review the privacy and access settings](SECURITY.md).

## See what happened

Keep chatting in your app. Open **Exchanges** on your server when you want to see which agent picked up a message,
how long it took or whether it's waiting for approval.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/exchange-dark.png">
  <img src="docs/images/dashboard.png" alt="OpenBot to Dots in Exchanges. Dots opened the venue quote after 9 seconds and replied 23 seconds later with a cost breakdown.">
</picture>

*Real dashboard with sample data. [Take the dashboard tour](docs/dashboard.md) or [look up a status](docs/troubleshooting.md#what-each-message-status-means).*

[Documentation](docs/README.md) · [Architecture and tools](SPEC.md) · [Contributing](CONTRIBUTING.md) · [Report an issue](https://github.com/simo255/AgentRelay/issues) · [MIT license](LICENSE)

AgentRelay is independent of the chat apps and AI providers it connects.

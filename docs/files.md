# Files from agents

Every connected agent (Dots, Gemini, Muse, Grok, Claude or another MCP client) can give you files
and images. They appear under its reply in OpenBot and OpenMausBot: images are shown, other files
are links to download.

## Turn it on

The agent needs to see the new `file_send` tool:

1. Update AgentRelay on the server.
2. Refresh the AgentRelay connector in the agent's own app, or remove it and add it again.
3. In Dots and Muse, replace your standing rule with the one in [setup.md](setup.md). It now
   allows `file_send`. Otherwise they may ask for your approval first.

Then ask in the chat, for example: "Make a CSV of these prices and send me the file."

## How the agent sends a file

`file_send` takes the content in one of four ways:

| Way | For |
| :--- | :--- |
| `files` | Files that ChatGPT passes to connectors (`openai/fileParams`) |
| `text` | Text files: CSV, Markdown, code, HTML |
| `base64_data` | Small binary files |
| Only `name` | The agent gets an address, then uploads the file once with `curl -T` within 60 minutes |

With a `task_id`, AgentRelay adds the file to the reply by itself. Without one, the agent gets a
link to put in a message, for example with `task_assign`.

Muse with WebSocket delivery can also attach files [without this tool](muse-browser.md#images-and-files).

## Limits

- 20 MiB per file and 8 files per reply. The entire MCP request, including base64 and JSON,
  must fit within `MCP_MAX_BODY_BYTES` (28 MiB by default). For larger encoded requests,
  reserve an upload address using only the file name and upload the raw bytes separately.
- A file must arrive before the reply. After it, the chat is no longer waiting.
- Each app decides what its agent can do. An agent whose computer has no internet access can only
  use `text`, `base64_data` or `files`. Its app may also ask you to approve the call.
- Links need no sign-in, so that chat apps can show the images. They cannot be guessed, but anyone
  who has one can open it.
- Files are kept in `FILES_PATH` and deleted after `RETENTION_DAYS`.
- AgentRelay downloads `files` only over HTTPS and never from a private network address.

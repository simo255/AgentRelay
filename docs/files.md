[Documentation](README.md) / Attachments

# Send and receive files

Attach a small CSV in your bot's chat and ask for a file back.

> Read the attached guest list. Count the guests by menu choice and send me a CSV with one row per menu.

Your chat app must pass the attachment to the ACP gateway. The agent needs a way to read it
and permission to send the result. Refresh the connector if it lacks `file_read` or `file_send`.

## From your chat to an agent

| What you attach | What reaches the agent |
| --- | --- |
| Text, CSV, code or a readable DOCX | Extracted text in the message, up to 24,000 characters per file and 48,000 total |
| Larger text document | A truncated preview when space permits, plus the full file if upload succeeds |
| Image or binary | A private attachment ID for compatible MCP agents, or a native upload with direct Muse or Gemini |
| A web link without file data | The address, which the agent may need permission to open |

The gateway accepts up to eight attachments, each up to 20 MiB.
Private uploads expire after **10 minutes** and have no public download URL. Treat their IDs as sensitive.
Inline text becomes part of the saved message and follows message retention.
For Muse or Gemini using only the MCP inbox, try a small text file first. Binary delivery can depend on the direct worker.

## From an agent to your chat

Images can appear inline and other files appear as download links. The sender should call
`file_send` **before** `task_submit`, using the same task ID. For example, these are the tool arguments
for a Dots reply.

```json
{
  "agent_id": "dots",
  "task_id": "<current task ID>",
  "name": "menus.csv",
  "text": "menu,guests\nstandard,16\nvegetarian,8\n"
}
```

| Input to `file_send` | When to use it |
| --- | --- |
| `text` | CSV, Markdown, HTML or source code |
| `files` | ChatGPT connector files through `openai/fileParams` |
| `base64_data` | Small binary content |
| `name` without content | Reserve an upload URL. Upload once with `curl -T` within 60 minutes, before submitting the reply. |

Without a task ID the agent gets a link it can include in another message.
[Direct Muse delivery](muse-browser.md#images-and-files) can also collect native attachments.

> [!WARNING]
> Anyone with a **reply link** can open the file without signing in. Avoid sharing private
> material this way. Files live in `FILES_PATH` and follow `RETENTION_DAYS`. [Protect your data](../SECURITY.md).

## When a file is missing

- **No attachment visible to the bot** · Check whether the chat app supplied the data. Try a short text file.
  For an expired private upload, attach it again in a new request.
- **Upload too large** · Replies allow eight files of up to 20 MiB each. MCP requests including JSON and base64
  must fit `MCP_MAX_BODY_BYTES` (28 MiB by default). Use a reserved upload for large encoded content.
- **Reply contains only a path** · Ask for `file_send`. A local path on the agent's machine is unavailable to the chat.
  Connector downloads require HTTPS and a public address.
- **Link points to the wrong host** · Check `HUB_BASE_URL`, restart or recreate the service and test with a new file.

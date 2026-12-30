[AgentRelay](README.md) / Security

# Security and privacy

## Report a vulnerability

Use **Security → Report a vulnerability** on the GitHub repository. Include reproduction steps
with private messages, tokens and account details removed. Keep security reports out of public issues.
Only the latest version on `main` receives fixes.

## Before connecting an account

AgentRelay is designed for **one trusted owner per server**. Messages pass through your server
and the providers you contact. A teammate also receives the context you give it.
Keep approvals enabled for sensitive actions. Instructions in prompts alone cannot enforce permissions.

| Credential | Who needs it |
| --- | --- |
| `UI_USERNAME` and `UI_PASSWORD` | The dashboard owner |
| `HUB_OAUTH_ADMIN_PASSWORD` | You, on the relay's OAuth approval page |
| Agent OAuth login or agent token | One agent identity. Choose the correct one when approving. |
| `HUB_API_TOKEN` | Trusted gateways and administration. It gives full relay access. |
| Webhook URL and signing secret | The relay and the relevant webhook service |
| Direct session file | The optional Gemini or Muse worker. Treat it like a signed-in account. |

Generate independent random secrets. Never include them in prompts, screenshots, logs or commits.
Cloud OAuth access tokens last 30 days. The dashboard warns within seven days of expiry.
Reconnect from the provider's app and verify its wake-up method.

## What gets stored

- **Server** · SQLite holds messages, replies and events in plain text. The data directory also holds OAuth state,
  subscriptions and files. By default, finished exchanges, events and reply files age out after 90 days.
  `RETENTION_DAYS=0` disables age-based cleanup.
- **Chat computer** · The gateway keeps session history on disk. Protect its sessions file and configure
  retention on the gateway too. Native chat tool credentials stay in the gateway process.
- **Direct connections** · [Muse](docs/muse-browser.md) shares one primary conversation for private direct messages.
  [Gemini](docs/gemini-conversations.md) keeps separate conversation keys. Both use undocumented interfaces
  that may stop working or expose the account to restrictions.
- **Providers and backups** · Local cleanup does not remove copies stored by providers or backups you created.

## What can be reached publicly

Expose the HTTPS proxy and keep ports 8000 and 8200 private. Keep dashboard authentication enabled.
Limit trusted proxies to the hosts that forward requests.

- `/health` and OAuth discovery are public. `/wake/muse` exposes a pending count and marker without message content.
- Anyone with a reply file's download link can open it. Treat links and private attachment IDs as sensitive.
  [File handling and expiration](docs/files.md).
- Keep service data, secrets and backups outside the web root. On Linux use `0700` for private directories
  and `0600` for sensitive files. On Windows restrict access to the account running the service.
  Processes sharing a Linux gateway account are inside its trust boundary.

## If a secret leaks

Revoke the exposed credential at its source, replace affected values and restart or recreate the relevant services.
For a web session, revoke it with the provider and sign in again. Update gateways that use a rotated admin token.
[Reconnect the agents](docs/setup.md) and check recent exchanges for unexpected activity.

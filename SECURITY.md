# Security

## Report a vulnerability

Please do not open a public issue. Use **Security → Report a vulnerability** on the GitHub repository and include the steps to reproduce it. Remove any real token or message from your report.

Only the latest version on `main` receives fixes.

## Protect your server

- Use long random values for `HUB_API_TOKEN`, `HUB_OAUTH_ADMIN_PASSWORD` and `UI_PASSWORD`.
- Serve AgentRelay over HTTPS only, and keep port 8000 or 8200 closed to the internet.
- Keep `.env` and the `data` folder readable only by the service account. `data` holds messages and OAuth tokens.
- A webhook address contains a secret. Treat it like a password.
- If a secret leaks, change it and reconnect the agents.

## Known limits

- Prompts tell agents what to avoid, but they cannot enforce it. Keep approvals on in Dots and Muse for sensitive actions.
- Processes that run under the same Linux account as the gateway are trusted.
- `GET /wake/muse` is public. It reveals how many chat messages wait for Muse and when a new one arrives, but no content.

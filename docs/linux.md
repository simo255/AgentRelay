[Documentation](README.md) / [Getting started](getting-started.md) / Native Linux

# Run AgentRelay on Ubuntu

This path uses a Python virtual environment, systemd and Caddy on one machine.
It's suited to a small VPS or an OpenMausBot installation that needs local bot delegation.
For a container deployment see [Docker with Caddy](getting-started.md#docker-with-caddy).

## 1. Check the host

Use a fresh Ubuntu server with Python 3.12+, a hostname pointing to it and inbound TCP 80 and 443.
Run the following commands in a root shell. Replace `relay.example.com` with your domain.

```bash
python3 --version
ss -ltnp | grep -E ':(80|443|8200)\b' || true
df -h /
free -h
```

If 80 or 443 is already in use, add a site to your existing proxy.
If `/opt/agentRelay` already exists, use [the update procedure](#update-an-existing-installation).

## 2. Install the application

On a fresh host using Caddy, install the packages and clone the source. Keep the code owned by root.
The service account needs write access to its data directory.

```bash
apt-get update
apt-get install -y git python3-venv caddy curl
git clone https://github.com/simo255/AgentRelay.git /opt/agentRelay
cd /opt/agentRelay
id -u agentrelay >/dev/null 2>&1 || useradd --system --home-dir /opt/agentRelay --shell /usr/sbin/nologin agentrelay
python3 -m venv .venv
.venv/bin/python -m pip install .
install -d -m 700 -o agentrelay -g agentrelay data secrets
```

Generate the initial credentials on the server. This creates a new file and refuses to overwrite an existing one.

```bash
.venv/bin/python - <<'PY'
from pathlib import Path
from secrets import token_urlsafe

domain = "relay.example.com"
values = {
    "HUB_BASE_URL": f"https://{domain}",
    "HUB_API_TOKEN": token_urlsafe(32),
    "HUB_OAUTH_ADMIN_PASSWORD": token_urlsafe(32),
    "UI_USERNAME": "relay-owner",
    "UI_PASSWORD": token_urlsafe(32),
}
path = Path(".env")
path.touch(mode=0o600, exist_ok=False)
with path.open("w") as out:
    for line in Path(".env.example").read_text().splitlines():
        key = line.partition("=")[0]
        print(f"{key}={values[key]}" if key in values else line, file=out)
PY
chown agentrelay:agentrelay .env
```

Check `HUB_BASE_URL` privately before continuing. Use the [credential guide](getting-started.md#choose-your-credentials)
to identify each secret. Keep the generated passwords out of logs.

## 3. Start the service

Create `/etc/systemd/system/agentRelay.service` with the following contents.

```ini
[Unit]
Description=AgentRelay
After=network.target

[Service]
User=agentrelay
Group=agentrelay
WorkingDirectory=/opt/agentRelay
EnvironmentFile=/opt/agentRelay/.env
ExecStart=/opt/agentRelay/.venv/bin/uvicorn agentRelay.main:app --host 127.0.0.1 --port 8200 --timeout-graceful-shutdown 3
Restart=always
RestartSec=3
RuntimeDirectory=agent-relay
RuntimeDirectoryMode=0700
TimeoutStopSec=5

[Install]
WantedBy=multi-user.target
```

```bash
systemctl daemon-reload
systemctl enable --now agentRelay
curl -fsS --retry 5 --retry-connrefused http://127.0.0.1:8200/health
```

Expect `"status":"ok"`. If the service fails, check `journalctl -u agentRelay -n 40` privately.

## 4. Add HTTPS and verify

Add this site block to `/etc/caddy/Caddyfile`. Keep other sites intact.

```caddyfile
relay.example.com {
    reverse_proxy 127.0.0.1:8200 {
        flush_interval -1
    }
}
```

```bash
caddy validate --config /etc/caddy/Caddyfile
systemctl enable --now caddy
systemctl reload caddy
curl -fsS https://relay.example.com/health
```

From `/opt/agentRelay` verify discovery and authenticated access. The verifier accepts the base URL
and token from the environment. Load only those two values from the generated file.

```bash
HUB_BASE_URL="$(sed -n 's/^HUB_BASE_URL=//p' .env)" \
HUB_API_TOKEN="$(sed -n 's/^HUB_API_TOKEN=//p' .env)" \
.venv/bin/python scripts/verify_install.py
```

Expect `OK: AgentRelay verification passed.` Then [connect both ends](getting-started.md#connect-both-ends).
The OpenMausBot example assumes a gateway with access to the private environment and sessions directory.
For [native delegation](bot-delegation.md#openmausbot), use the same trusted account for the host gateway and relay.

## Update an existing installation

Back up the private configuration, state and gateway sessions. On the machine managing deployments,
copy [deploy.example.toml](../deploy.example.toml) to `deploy.toml` once and configure your targets.
Run `python scripts/deploy.py --check` from a clean checkout, review the targets and follow
[the deployment playbook](../AGENTS.md) for installation and rollback. Restart existing gateway processes
and verify a fresh reply. The deployment script leaves the environment, service unit and Muse worker alone.

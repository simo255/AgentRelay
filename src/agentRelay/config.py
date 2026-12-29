"""Application configuration loaded from environment variables."""

import ipaddress
import logging
from functools import lru_cache
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})
_WEAK_VALUES = frozenset({"admin", "password", "secret", "changeme", "change-me", "123456", "test"})
# One full 20 MiB file encoded in base64 plus the JSON-RPC envelope.
DEFAULT_MCP_MAX_BODY_BYTES = 28 * 1024 * 1024
OAUTH_MAX_CLIENTS = 100


def _normalize_hostname(raw: str) -> str | None:
    """Extract a normalized lowercase hostname (IPv6 unbracketed) from a host or URL."""
    entry = raw.strip()
    if not entry:
        return None
    try:
        return str(ipaddress.ip_address(entry))
    except ValueError:
        pass
    parsed = urlparse(entry if "://" in entry else f"http://{entry}")
    host = parsed.hostname
    if not host:
        return None
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host.lower()


class Settings(BaseSettings):
    """Runtime settings for AgentRelay."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Core Hub
    hub_base_url: str = "http://localhost:8000"
    trusted_proxies: str = "127.0.0.1,::1"
    allowed_hosts: str = ""
    hub_api_token: str = ""
    hub_oauth_admin_password: str = ""
    ui_auth_enabled: bool = True
    ui_username: str = ""
    ui_password: str = ""
    docs_enabled: bool = False
    agent_api_tokens: str = ""
    oauth_state_path: str = "./data/oauth_state.json"
    # Images and files received from agents. Deleted with the messages.
    files_path: str = "./data/files"
    database_url: str = "sqlite+aiosqlite:///./data/agentRelay.db"
    # Finished tasks and events older than this are deleted. 0 keeps everything.
    retention_days: int = Field(default=90, ge=0)

    # OpenMausBot
    dots_bot_id: str = ""
    muse_bot_id: str = ""
    gemini_bot_id: str = ""
    grok_bot_id: str = ""
    relay_socket: str = ""
    mausbot_mcp_url: str = ""
    mausbot_webhook_url: str = ""
    mausbot_webhook_secret: str = ""
    mausbot_timeout_sec: float = 15.0
    # Send problems to the webhook above. Each alert starts one bot turn.
    alerts_enabled: bool = True

    # OpenBot, alerts only
    openbot_webhook_url: str = ""
    openbot_webhook_secret: str = ""

    # Grok Bot: optional webhook routine trigger, signed as Standard Webhooks.
    grok_webhook_url: str = ""
    grok_webhook_secret: str = ""

    # Meta Muse: file with the muse.ai login used to wake it. Empty turns the wake-up off.
    muse_session_path: str = ""
    muse_browser_venv: str = ""
    muse_ws_bundle: str = ""
    # Gemini Agent: file with the dedicated Google web session. Empty keeps the inbox.
    gemini_session_path: str = ""
    # Optional persistent Chrome profile for on-demand session renewal on SignedOut.
    gemini_profile_path: str = ""
    gemini_chrome_user: str = ""

    # OpenAI Dots
    dots_mcp_events_enabled: bool = True
    dots_event_webhook_url: str = ""
    mcp_subscriptions_path: str = "./data/mcp_subscriptions.json"
    oauth_max_clients: int = Field(default=OAUTH_MAX_CLIENTS, ge=1)
    mcp_max_body_bytes: int = Field(default=DEFAULT_MCP_MAX_BODY_BYTES, ge=1)

    def is_local(self) -> bool:
        """Return True when configured for a local or test host."""
        host = (urlparse(self.hub_base_url).hostname or "").lower()
        return host in _LOCAL_HOSTS

    def trusted_proxy_networks(
        self,
    ) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """Return parsed IP networks for peers trusted to supply X-Forwarded-* headers."""
        networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
        for raw in self.trusted_proxies.split(","):
            entry = raw.strip()
            if not entry:
                continue
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError:
                logger.warning("Ignoring invalid trusted_proxies entry: %r", entry)
        return tuple(networks)

    def is_trusted_proxy(self, client_host: str | None) -> bool:
        """Return True when client_host belongs to a configured trusted proxy network."""
        if not client_host:
            return False
        try:
            addr = ipaddress.ip_address(client_host.strip())
        except ValueError:
            return False
        candidates = [addr]
        if addr.version == 6 and addr.ipv4_mapped is not None:
            candidates.append(addr.ipv4_mapped)
        for net in self.trusted_proxy_networks():
            for candidate in candidates:
                if candidate.version == net.version and candidate in net:
                    return True
        return False

    def allowed_hostnames(self) -> frozenset[str]:
        """Return normalized allowed public hostnames, always including hub_base_url's host."""
        hosts: set[str] = set()
        base_host = _normalize_hostname(self.hub_base_url)
        if base_host:
            hosts.add(base_host)
        for raw in self.allowed_hosts.split(","):
            normalized = _normalize_hostname(raw)
            if normalized:
                hosts.add(normalized)
        return frozenset(hosts)

    def validate_secrets(self) -> None:
        """Refuse placeholder values everywhere and weak/empty secrets on non-local hosts."""
        errors: list[str] = []
        checks: list[tuple[str, str, int]] = [
            ("HUB_API_TOKEN", self.hub_api_token, 16),
            ("HUB_OAUTH_ADMIN_PASSWORD", self.hub_oauth_admin_password, 12),
        ]
        if self.ui_auth_enabled:
            checks.append(("UI_USERNAME", self.ui_username, 1))
            checks.append(("UI_PASSWORD", self.ui_password, 12))

        local = self.is_local()
        for name, value, min_len in checks:
            stripped = value.strip()
            lowered = stripped.lower()
            if "change-me" in lowered:
                errors.append(f"{name} still uses a placeholder 'change-me' value")
                continue
            if local:
                continue
            if not stripped:
                errors.append(f"{name} must not be empty")
            elif lowered in _WEAK_VALUES:
                errors.append(f"{name} uses a weak default value")
            elif len(stripped) < min_len:
                errors.append(f"{name} must be at least {min_len} characters")

        if errors:
            raise RuntimeError(
                "Invalid security configuration:\n- " + "\n- ".join(errors)
                + "\nGenerate strong values with: "
                "python -c \"import secrets; print(secrets.token_urlsafe(32))\""
            )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()

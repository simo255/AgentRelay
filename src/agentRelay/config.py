"""Application configuration loaded from environment variables."""

from functools import lru_cache
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})
_WEAK_VALUES = frozenset({"admin", "password", "secret", "changeme", "change-me", "123456", "test"})
DEFAULT_MCP_MAX_BODY_BYTES = 2 * 1024 * 1024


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
    mcp_max_body_bytes: int = Field(default=DEFAULT_MCP_MAX_BODY_BYTES, ge=1)

    def is_local(self) -> bool:
        """Return True when configured for a local or test host."""
        host = (urlparse(self.hub_base_url).hostname or "").lower()
        return host in _LOCAL_HOSTS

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

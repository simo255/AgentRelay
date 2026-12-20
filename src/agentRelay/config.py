"""Application configuration loaded from environment variables."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings for AgentRelay."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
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
    # Images and files received from Muse. Deleted with the messages.
    files_path: str = "./data/files"
    database_url: str = "sqlite+aiosqlite:///./data/agentRelay.db"
    # Finished tasks and events older than this are deleted. 0 keeps everything.
    retention_days: int = Field(default=90, ge=0)

    # OpenMausBot
    zoudot_bot_id: str = ""
    muse_bot_id: str = ""
    gemini_bot_id: str = ""
    zoudot_socket: str = ""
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

    # OpenAI Dots
    dots_mcp_events_enabled: bool = True
    dots_event_webhook_url: str = ""
    mcp_subscriptions_path: str = "./data/mcp_subscriptions.json"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()

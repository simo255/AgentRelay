"""Shared pytest fixtures for AgentRelay tests."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from agentRelay.config import Settings
from agentRelay.main import create_app


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    """Create isolated test settings with a temporary SQLite database."""
    db_file = tmp_path / "test_agentRelay.db"
    return Settings(
        hub_base_url="http://testserver",
        hub_api_token="test-secret-token",
        hub_oauth_admin_password="test-admin-password",
        ui_username="test-ui-user",
        agent_api_tokens="dots=dots-only-token,duet=duet-only-token",
        oauth_state_path=str(tmp_path / "oauth_state.json"),
        files_path=str(tmp_path / "files"),
        database_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
        mausbot_webhook_url="",
        mausbot_webhook_secret="mausbot-secret",
        mausbot_mcp_url="",
        muse_session_path="",
        muse_browser_venv="",
        muse_ws_bundle="",
        dots_mcp_events_enabled=True,
        dots_event_webhook_url="",
        mcp_subscriptions_path=str(tmp_path / "mcp_subscriptions.json"),
    )


@pytest.fixture
async def app_instance(test_settings: Settings):
    """Create a FastAPI app instance and run its lifespan in a single task."""
    app = create_app(test_settings)
    ready = asyncio.Event()
    stop = asyncio.Event()

    async def _run_lifespan() -> None:
        async with app.router.lifespan_context(app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(_run_lifespan())
    await ready.wait()
    try:
        yield app
    finally:
        stop.set()
        await task


@pytest.fixture
async def client(app_instance) -> AsyncIterator[httpx.AsyncClient]:
    """Async HTTPX client bound to the ASGI app."""
    transport = httpx.ASGITransport(app=app_instance)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac

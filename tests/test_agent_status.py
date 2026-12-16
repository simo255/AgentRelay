"""The status of an agent is deduced from its login, activity and wake-up signal."""

import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from agentRelay.db.models import Agent

UI = ("test-ui-user", "test-admin-password")


async def _status(client, agent: str) -> str:
    headers = {"Authorization": "Bearer test-secret-token"}
    agents = (await client.get("/api/status", headers=headers)).json()["agents"]
    return next(a["status"] for a in agents if a["id"] == agent)


async def _seen(state, agent: str, minutes_ago: float) -> None:
    async with state.session_factory() as session:
        await session.execute(update(Agent).where(Agent.id == agent).values(
            last_seen_at=datetime.now(UTC) - timedelta(minutes=minutes_ago)))
        await session.commit()


def _login(state, agent: str, seconds: float) -> None:
    state.auth_manager.access_tokens[agent] = SimpleNamespace(
        agent_id=agent, expires_at=time.time() + seconds)


def _subscribe(state, days: float) -> None:
    state.mcp_event_manager.subscriptions["s"] = SimpleNamespace(
        to_agent="dots", event_name="task.assigned",
        refresh_before=(datetime.now(UTC) + timedelta(days=days)).isoformat())


async def test_dots_status(client, app_instance):
    state = app_instance.state
    assert await _status(client, "dots") == "disconnected"
    await _seen(state, "dots", 1)
    assert await _status(client, "dots") == "active"
    await _seen(state, "dots", 6)
    assert await _status(client, "dots") == "disconnected"
    _subscribe(state, 1)
    assert await _status(client, "dots") == "ready"
    _subscribe(state, -1)
    assert await _status(client, "dots") == "disconnected"
    state.bridges["dots"].mcp_events_enabled = False
    assert await _status(client, "dots") == "asleep"
    await _seen(state, "dots", 1)
    _login(state, "dots", -1)
    assert await _status(client, "dots") == "disconnected"


async def test_muse_and_mausbot_status(client, app_instance):
    state = app_instance.state
    state.started_at = time.monotonic() - 500
    _login(state, "muse", 86400 * 20)
    assert await _status(client, "muse") == "asleep"
    page = await client.get("/ui/partials/exchanges", auth=UI)
    assert ">Asleep</span>" not in page.text  # Muse was never used here.
    await _seen(state, "muse", 30)
    page = await client.get("/ui/partials/exchanges", auth=UI)
    assert ">Asleep</span>" in page.text
    await client.get("/wake/muse")
    assert await _status(client, "muse") == "ready"

    assert await _status(client, "mausbot") == "disconnected"
    state.bridges["mausbot"].webhook_url = "http://127.0.0.1:1/hooks/a/b"
    assert await _status(client, "mausbot") == "ready"


@pytest.mark.parametrize("sender, token, status", [
    ("dots", "dots-only-token", "active"),
    ("dots", "test-secret-token", "disconnected"),
    ("mausbot", "test-secret-token", "active"),
])
async def test_only_the_agent_itself_counts_as_active(client, sender, token, status):
    created = await client.post(
        "/api/tasks", headers={"Authorization": f"Bearer {token}"},
        json={"from_agent": sender, "to_agent": "duet", "title": "t", "instructions": "i"})
    assert created.status_code == 201
    assert await _status(client, sender) == status


async def test_dashboard_message_does_not_make_the_sender_active(client):
    sent = await client.post("/ui/dispatch", auth=UI, data={
        "from_agent": "dots", "to_agent": "duet", "title": "T", "instructions": "I"})
    assert sent.status_code == 200
    assert await _status(client, "dots") == "disconnected"

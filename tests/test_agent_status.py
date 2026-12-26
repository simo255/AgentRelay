"""The status of an agent is deduced from its login, activity and wake-up signal."""

import os
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from agentRelay.auth import AccessTokenRecord, AuthManager
from agentRelay.bridges import gemini_session
from agentRelay.bridges.gemini_bridge import SIGNED_OUT, GeminiDirect
from agentRelay.bridges.gemini_transport import Rejected, SignedOut
from agentRelay.db.models import Agent
from agentRelay.ui.monitor import login_issue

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


async def test_expired_login_stays_visible_until_a_new_one(app_instance, test_settings):
    auth = app_instance.state.auth_manager

    def login(token, seconds):
        auth.access_tokens[token] = AccessTokenRecord(token, "c", time.time() + seconds, "dots")
        auth._save_state()

    login("old", -5)
    assert auth.authenticate_bearer("old") is None
    assert login_issue("dots", app_instance.state)[0] == "login_expired"
    restarted = SimpleNamespace(auth_manager=AuthManager(test_settings))
    assert login_issue("dots", restarted)[0] == "login_expired"
    assert restarted.auth_manager.authenticate_bearer("old") is None

    login("new", 86400 * 30)
    assert login_issue("dots", app_instance.state)[0] is None
    assert list(auth.access_tokens) == ["new"]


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
    sent = await client.post(
        "/ui/dispatch",
        auth=UI,
        headers={"Sec-Fetch-Site": "same-origin"},
        data={"from_agent": "dots", "to_agent": "duet", "title": "T", "instructions": "I"},
    )
    assert sent.status_code == 200
    assert await _status(client, "dots") == "disconnected"


@pytest.fixture
def gemini(app_instance, tmp_path):
    """The direct wake-up of Gemini, without any call to Google."""
    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    router.bridges["gemini"].direct = direct
    direct.session_path.write_text("{}", encoding="utf-8")
    direct._deliver = lambda prompt: "Agent OK"
    return direct


async def test_gemini_is_ready_and_its_replies_count_as_activity(client, app_instance, gemini):
    state = app_instance.state
    await _seen(state, "gemini", 3 * 1440)
    assert await _status(client, "gemini") == "ready"
    task, _ = await state.router.assign_task("mausbot", "gemini", "Hi", "Hello")
    await state.router.wait_for_task(task.id, 5)
    assert await _status(client, "gemini") == "active"


async def test_gemini_needs_a_new_sign_in(client, app_instance, gemini):
    async def ask():
        task, _ = await app_instance.state.router.assign_task("mausbot", "gemini", "Hi", "Hello")
        return await app_instance.state.router.wait_for_task(task.id, 5)

    async def page(path="exchanges"):
        return (await client.get("/ui/partials/" + path, auth=UI)).text

    def fail(error):
        def deliver(prompt):
            raise error
        gemini._deliver = deliver

    # Another failure says nothing about the sign-in.
    fail(Rejected("response limit"))
    task = await ask()
    assert await _status(client, "gemini") == "ready"
    assert "not known whether the agent got" in await page("exchange/" + task.id)

    fail(SignedOut())
    task = await ask()
    assert task.error_message == SIGNED_OUT
    assert await _status(client, "gemini") != "ready"
    assert "Gemini can no longer be woken" in await page()
    assert "#setup/gemini" in await page("exchange/" + task.id)

    # A new session file is trusted without a restart.
    gemini.session_path.write_text("{} ", encoding="utf-8")
    later = time.time_ns() + 10**9
    os.utime(gemini.session_path, ns=(later, later))
    assert await _status(client, "gemini") == "ready"
    gemini.session_path.unlink()
    assert await _status(client, "gemini") != "ready"


@pytest.mark.parametrize("code, error", [(302, SignedOut), (503, Rejected)])
def test_only_a_redirect_means_signed_out(tmp_path, monkeypatch, code, error):
    transport = httpx.MockTransport(lambda _: httpx.Response(code, headers={"Location": "/x"}))
    real = httpx.Client
    monkeypatch.setattr(gemini_session, "load", lambda path: (None, [], {}))
    monkeypatch.setattr(gemini_session, "load_thread", lambda path: ("", "", ""))
    monkeypatch.setattr(gemini_session.httpx, "Client",
                        lambda **kw: real(transport=transport))
    with pytest.raises(error) as caught:
        with gemini_session.open_session(tmp_path / "s.json"):
            pass
    assert type(caught.value) is error

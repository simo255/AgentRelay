"""Problems are sent to OpenMausBot once, and again only when it helps."""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from agentRelay import alerts
from agentRelay.alerts import AlertMonitor
from agentRelay.db.models import EventLog, Task
from agentRelay.ui.monitor import agent_issue

DAY = 86400


@pytest.fixture
def hook(app_instance, monkeypatch):
    """Record what the OpenMausBot webhook receives."""
    box = SimpleNamespace(sent=[], status=202)

    def respond(request: httpx.Request) -> httpx.Response:
        if box.status == 202:
            box.sent.append(json.loads(request.content))
        return httpx.Response(box.status)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "agentRelay.bridges.mausbot_bridge.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(respond), **kw),
    )
    app_instance.state.bridges["mausbot"].webhook_url = "http://127.0.0.1:8800/hooks/a/b"
    return box


def _login(state, agent: str, seconds: float) -> None:
    state.auth_manager.access_tokens[agent] = SimpleNamespace(
        agent_id=agent, expires_at=time.time() + seconds
    )


async def _message(state, agent: str, age_sec: float, title: str = "Hello") -> str:
    task = await state.repository.create_task("mausbot", agent, title, "private text")
    async with state.session_factory() as session:
        await session.execute(update(Task).where(Task.id == task.id).values(
            created_at=datetime.now(UTC) - timedelta(seconds=age_sec)))
        await session.commit()
    return task.id


async def test_login_alert_at_each_stage(app_instance, hook):
    state = app_instance.state
    monitor = AlertMonitor(state)
    expected = 0
    for left, new in ((8 * DAY, 0), (6 * DAY, 1)):
        _login(state, "muse", left)
        await monitor.check()
        expected += new
        assert len(hook.sent) == expected
    # The same login is not repeated, even after a restart.
    await AlertMonitor(state).check()
    assert len(hook.sent) == 1
    assert hook.sent[0]["event"] == "alert"
    assert "Muse: The connection expires soon" in hook.sent[0]["message"]

    _login(state, "muse", DAY / 2)
    await monitor.check()
    await monitor.check()
    assert len(hook.sent) == 2
    _login(state, "muse", -1)
    await monitor.check()
    assert "has expired" in hook.sent[2]["message"]


async def test_sleeping_muse_does_not_hide_its_login(app_instance):
    state = app_instance.state
    state.started_at = time.monotonic() - 500
    assert agent_issue("muse", state, True) == "watch_stopped"
    _login(state, "muse", 2 * DAY)
    assert agent_issue("muse", state, True) == "login_expiring"


@pytest.mark.parametrize("agent, age, alerted", [
    ("dots", 300, False), ("dots", 700, True), ("muse", 700, False), ("muse", 1600, True),
    ("dots", 2 * DAY, False),
])
async def test_message_without_reply(app_instance, hook, agent, age, alerted):
    state = app_instance.state
    await _message(state, agent, age)
    await AlertMonitor(state).check()
    await AlertMonitor(state).check()
    assert len(hook.sent) == int(alerted)
    if alerted:
        assert "Hello" in hook.sent[0]["message"]
        assert "private text" not in hook.sent[0]["message"]


async def test_problems_are_grouped_and_kept_while_openmausbot_is_down(app_instance, hook):
    state = app_instance.state
    await _message(state, "dots", 700, "First")
    await _message(state, "duet", 700, "Second")
    hook.status = 500
    await AlertMonitor(state).check()
    assert hook.sent == []
    hook.status = 202
    await AlertMonitor(state).check()
    assert len(hook.sent) == 1
    assert "First" in hook.sent[0]["message"] and "Second" in hook.sent[0]["message"]


async def test_lost_subscription_waits_then_reminds_daily(app_instance, hook, monkeypatch):
    state = app_instance.state
    monitor = AlertMonitor(state)
    await monitor.check()
    assert hook.sent == []  # Dots was never connected.
    await state.repository.touch_agent("dots")
    await monitor.check()
    assert hook.sent == []
    monkeypatch.setattr(alerts, "SUBSCRIPTION_GRACE_SEC", 0)
    await monitor.check()
    await monitor.check()
    assert len(hook.sent) == 1 and "Dots is not subscribed" in hook.sent[0]["message"]
    async with state.session_factory() as session:
        await session.execute(update(EventLog).values(
            created_at=datetime.now(UTC) - timedelta(days=1, minutes=1)))
        await session.commit()
    await monitor.check()
    assert len(hook.sent) == 2


async def test_muse_approval_and_quota(app_instance, hook):
    state = app_instance.state
    monitor = AlertMonitor(state)
    task = await state.repository.create_task("mausbot", "muse", "Book", "private text")
    await monitor.approval_needed(task, "Allow api.github.com")
    await monitor.approval_needed(task, "Allow api.github.com")
    assert len(hook.sent) == 1
    assert "“Book”: Muse needs your approval" in hook.sent[0]["message"]
    assert "Allow api.github.com" in hook.sent[0]["message"]
    assert "private text" not in hook.sent[0]["message"]

    state.bridges["muse"].out_of_credits = True
    assert agent_issue("muse", state, True) == "muse_quota"
    await monitor.check()
    await monitor.check()
    assert len(hook.sent) == 2
    assert "used all of its quota" in hook.sent[1]["message"]

    state.bridges["muse"].out_of_credits = False
    state.bridges["muse"].quota = {
        "percent": 96, "plan": "Muse Free", "reset": time.time() + 3600,
        "status": "SUFFICIENT", "topup": None, "topup_label": None,
    }
    await monitor.check()
    await monitor.check()
    assert len(hook.sent) == 3
    assert "close to its quota limit" in hook.sent[2]["message"]

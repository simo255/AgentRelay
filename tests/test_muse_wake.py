"""A message wakes a sleeping Muse with the login file, and failures are explained."""

import asyncio
import json
import secrets
import time
from types import SimpleNamespace

import httpx
import pytest

from agentRelay.alerts import AlertMonitor
from agentRelay.ui.monitor import agent_issue, muse_watching

SAMPLE = secrets.token_hex(12)
SECRET = f"test_session={SAMPLE}; other=a=b"


@pytest.fixture
def muse(app_instance, monkeypatch, tmp_path):
    """Fake muse.ai, with a login file and a Muse that has been asleep for long."""
    state = app_instance.state
    box = SimpleNamespace(calls=[], status=200, state=state, bridge=state.bridges["muse"])
    box.file = tmp_path / "muse_session.txt"
    box.file.write_text(f"vm_id=vm-1\ncookie={SECRET}\n", encoding="utf-8")
    box.bridge.session_path = str(box.file)
    state.started_at = state.muse_polled_at = time.monotonic() - 500
    state.router.wake_retry_delays = ()

    def respond(request: httpx.Request) -> httpx.Response:
        box.calls.append(request)
        if box.status == 0:
            raise httpx.ConnectError("down")
        status = box.status.pop(0) if isinstance(box.status, list) else box.status
        return httpx.Response(status, headers={"Location": "https://evil.example/"})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        "agentRelay.bridges.muse_bridge.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(respond), **kw),
    )

    async def send(sender: str = "mausbot", notify_origin: bool = False):
        return await state.router.assign_task(
            sender, "muse", "Hi", "private text", notify_origin=notify_origin)

    box.send = send
    return box


async def test_sleeping_muse_is_woken_once(muse):
    task, result = await muse.send()
    assert result.delivered and result.delivery_method == "muse_wake"
    assert task.status == "dispatched"
    (call,) = muse.calls
    assert str(call.url) == "https://muse.ai/api/hatch/vm/wake"
    assert json.loads(call.content) == {"vm_id": "vm-1", "retry_count": 0}
    assert call.headers["cookie"] == SECRET
    # It is still waking up, so a second message needs no second call.
    await muse.send()
    assert len(muse.calls) == 1


async def test_no_call_when_useless(muse):
    await muse.send("dots")
    await muse.send(notify_origin=True)
    muse.state.muse_polled_at = time.monotonic()
    _, result = await muse.send()
    assert result.delivered
    muse.state.muse_polled_at -= 500
    muse.bridge.session_path = ""
    _, result = await muse.send()
    assert result.delivered and result.status == "queued"
    assert muse.calls == []


@pytest.mark.parametrize("status, refused", [
    (307, True), (400, True), (401, True), (403, True), (429, False), (503, False), (0, False),
])
async def test_failures(muse, caplog, status, refused):
    muse.status = status
    task, result = await muse.send()
    assert not result.delivered and task.status == "queued"
    assert muse.bridge.refused is refused and muse.bridge.retry_wake is not refused
    assert len(muse.calls) == 1  # A redirect is not followed.
    assert SAMPLE not in caplog.text + result.detail
    expected = "muse_wake_refused" if refused else None
    assert agent_issue("muse", muse.state, True) == expected

    muse.status = 200
    _, result = await muse.send()
    assert result.delivered and not muse.bridge.refused


@pytest.mark.parametrize("content", [None, "", "vm_id=vm-1\n", "vm_id=vm-1\ncookie=very-secré\n"])
async def test_bad_login_file(muse, caplog, content):
    if content is None:
        muse.file.unlink()
    else:
        muse.file.write_text(content, encoding="utf-8")
    _, result = await muse.send()
    assert not result.delivered and muse.bridge.refused and muse.calls == []
    assert "very-secr" not in caplog.text + result.detail


async def test_temporary_failure_is_retried(muse):
    muse.status = [503, 200]
    muse.state.router.wake_retry_delays = (0.0,)
    await muse.send()
    async with asyncio.timeout(5):
        while len(muse.calls) < 2 or not muse.bridge.woken_at:
            await asyncio.sleep(0.01)
    assert len(muse.calls) == 2 and muse.bridge.woken_at


async def test_browser_shared_until_poll(muse, monkeypatch):
    import asyncio
    ready = asyncio.Event()
    calls = []

    async def launch():
        calls.append(True)
        await ready.wait()
        # Windows measures time in steps of 15 ms, and the poll must come after the wake-up.
        muse.state.muse_polled_at = time.monotonic() + 0.1

    muse.bridge.browser_venv = "/opt/test"
    monkeypatch.setattr(muse.bridge, "_browser_once", launch)
    await muse.send()
    await muse.send()
    ready.set()
    await asyncio.wait_for(muse.bridge.worker, 2)
    assert calls == [True] and not muse.calls


async def test_sleep_is_normal_unless_the_watch_is_gone(muse):
    state = muse.state
    assert muse_watching(state)
    await muse.send()
    assert muse_watching(state)
    muse.bridge.woken_at -= 200  # Woken 200 seconds ago, and still no poll.
    assert agent_issue("muse", state, True) == "watch_stopped"
    state.muse_polled_at = muse.bridge.woken_at + 9
    assert agent_issue("muse", state, True) is None


async def test_refused_login_is_alerted_once(muse, monkeypatch):
    sent = []

    async def alert(text: str) -> bool:
        sent.append(text)
        return True

    monkeypatch.setattr(muse.state.bridges["mausbot"], "send_alert", alert)
    muse.status = 401
    await muse.send()
    await AlertMonitor(muse.state).check()
    await AlertMonitor(muse.state).check()
    assert len(sent) == 1 and "Muse can no longer be woken" in sent[0]

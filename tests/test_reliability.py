"""Task privacy, wake-up retries, cleanup of old data and chats during a restart."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import update

from agentRelay.acp import ACPGateway, ACPSessionStore
from agentRelay.core.schemas import DispatchResult
from agentRelay.db.models import EventLog, Task, utc_now

ADMIN = {"Authorization": "Bearer test-secret-token"}
DOTS = {"Authorization": "Bearer dots-only-token"}
DUET = {"Authorization": "Bearer duet-only-token"}


async def test_agent_cannot_touch_a_task_of_others(client, app_instance) -> None:
    router = app_instance.state.router
    task, _ = await router.assign_task("mausbot", "dots", "t", "private", wake_target=False)
    url = f"/api/tasks/{task.id}"

    assert (await client.get(url, headers=DUET)).status_code == 404
    assert (await client.get(f"{url}/wait?timeout=0.1", headers=DUET)).status_code == 404
    assert (await client.post(f"{url}/cancel", headers=DUET)).status_code == 404
    assert (await client.post(f"{url}/dispatch", headers=DUET)).status_code == 404
    for query in ("", "?agent_id=dots"):
        assert (await client.get(f"/api/tasks{query}", headers=DUET)).json() == []

    # The recipient reads it, but only the sender controls it.
    assert (await client.get(url, headers=DOTS)).json()["instructions"] == "private"
    assert len((await client.get("/api/tasks", headers=DOTS)).json()) == 1
    assert (await client.post(f"{url}/cancel", headers=DOTS)).status_code == 403
    assert (await client.post(f"{url}/dispatch", headers=DOTS)).status_code == 403
    assert (await router.repository.get_task(task.id)).status == "queued"

    # OpenMausBot's gateway uses the admin token.
    assert (await client.get(url, headers=ADMIN)).status_code == 200
    assert (await client.post(f"{url}/dispatch", headers=ADMIN)).status_code == 200
    assert (await client.post(f"{url}/cancel", headers=ADMIN)).json()["status"] == "failed"


async def test_agents_still_message_each_other(client, app_instance) -> None:
    created = await client.post("/api/tasks", headers=DOTS, json={
        "from_agent": "dots", "to_agent": "duet", "title": "t", "instructions": "opinion?"})
    url = f"/api/tasks/{created.json()['task']['id']}"
    answer = {"agent_id": "duet", "result": "yes"}
    assert (await client.post(f"{url}/submit", headers=DUET, json=answer)).status_code == 200
    assert (await client.get(f"{url}/wait", headers=DOTS)).json()["result"] == "yes"


def _flaky_wake(app, monkeypatch, outcomes: list[bool]) -> AsyncMock:
    async def wake(task):
        ok = outcomes.pop(0)
        return DispatchResult(
            task_id=task.id, agent_id="dots", delivered=ok,
            status="dispatched" if ok else "queued", delivery_method="test",
        )

    mock = AsyncMock(side_effect=wake)
    monkeypatch.setattr(app.state.bridges["dots"], "wake", mock)
    return mock


async def _retries_done(router) -> None:
    await asyncio.wait_for(asyncio.gather(*router._retry_jobs), 5)


async def test_failed_dots_wake_is_retried(app_instance, monkeypatch) -> None:
    router = app_instance.state.router
    router.wake_retry_delays = (0.01, 0.01, 0.01)
    wake = _flaky_wake(app_instance, monkeypatch, [False, False, True])
    task, _ = await router.assign_task("mausbot", "dots", "t", "i")
    assert task.status == "queued"
    await _retries_done(router)
    assert wake.await_count == 3
    assert (await router.repository.get_task(task.id)).status == "dispatched"


async def test_retries_give_up(app_instance, monkeypatch) -> None:
    router = app_instance.state.router
    router.wake_retry_delays = (0.01, 0.01)
    wake = _flaky_wake(app_instance, monkeypatch, [False] * 3)
    await router.assign_task("mausbot", "dots", "t", "i")
    await _retries_done(router)
    assert wake.await_count == 3
    assert not router._unread_retries


@pytest.mark.parametrize("stop", ["read", "cancelled"])
async def test_retry_stops_when_useless(app_instance, monkeypatch, stop) -> None:
    router = app_instance.state.router
    router.wake_retry_delays = (0.2,)
    wake = _flaky_wake(app_instance, monkeypatch, [False])
    task, _ = await router.assign_task("mausbot", "dots", "t", "i")
    if stop == "read":
        await router.list_tasks_for_agent("dots")
    else:
        await router.cancel_task(task.id)
    await _retries_done(router)
    assert wake.await_count == 1


async def test_purge_keeps_recent_and_open_tasks(app_instance) -> None:
    router, repo = app_instance.state.router, app_instance.state.repository
    tasks = {}
    for name in ("old", "open", "recent"):
        tasks[name], _ = await router.assign_task(
            "mausbot", "muse", name, "i", wake_target=False,
            parent_task_id=tasks["old"].id if name == "recent" else None,
        )
    for name in ("old", "recent"):
        await router.submit_task(tasks[name].id, "muse", "done")
    before = utc_now() - timedelta(days=100)
    async with app_instance.state.session_factory() as session:
        await session.execute(
            update(Task).where(Task.title != "recent").values(updated_at=before)
        )
        await session.execute(update(EventLog).where(EventLog.id == 1).values(created_at=before))
        await session.commit()

    assert await repo.purge(90) == (1, 1)
    assert await repo.get_task(tasks["old"].id) is None
    assert (await repo.get_task(tasks["open"].id)).status == "queued"
    recent = await repo.get_task(tasks["recent"].id)
    assert recent.result == "done" and recent.parent_task_id is None
    assert await repo.purge(90) == (0, 0)


async def _ask(handler, timeout_sec: float, tmp_path, monkeypatch) -> tuple[list[dict], list[str]]:
    """Run one chat turn against a fake server. `handler` answers the wait requests."""
    monkeypatch.setattr("agentRelay.acp.gateway.RECONNECT_DELAY", 0.01)
    sent, paths = [], []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/wait"):
            return handler(request)
        return httpx.Response(201, json={"task": {"id": "t1"}})

    async def write(message: dict) -> None:
        sent.append(message)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        store = ACPSessionStore(path=tmp_path / "sessions.json")
        gateway = ACPGateway("http://relay", "t", "muse", timeout_sec, store, http, write)
        await gateway.handle_message({"id": 1, "method": "session/new"}, http)
        sid = sent[-1]["result"]["sessionId"]
        await gateway.handle_message(
            {"id": 2, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "hi"}},
            http,
        )
        await asyncio.wait_for(gateway._inflight_prompts[sid], 5)
    return sent, paths


async def test_chat_survives_a_server_restart(tmp_path, monkeypatch) -> None:
    outages = [httpx.ReadError("closed"), httpx.ConnectError("refused"), 502, 503]

    def wait(request: httpx.Request) -> httpx.Response:
        if outages:
            outage = outages.pop(0)
            if isinstance(outage, Exception):
                raise outage
            return httpx.Response(outage)
        return httpx.Response(200, json={"id": "t1", "status": "completed", "result": "hello"})

    sent, paths = await _ask(wait, 5, tmp_path, monkeypatch)
    assert sent[-2]["params"]["update"]["content"]["text"] == "hello"
    assert sent[-1]["result"] == {"stopReason": "end_turn"}
    assert paths.count("/api/tasks") == 1
    assert not any(path.endswith("/cancel") for path in paths)


async def test_chat_still_times_out_when_server_stays_down(tmp_path, monkeypatch) -> None:
    def wait(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    sent, paths = await _ask(wait, 0.3, tmp_path, monkeypatch)
    assert "Timed out" in sent[-2]["params"]["update"]["content"]["text"]
    assert paths[-1].endswith("/cancel")


async def test_refused_wait_closes_the_task(tmp_path, monkeypatch) -> None:
    sent, paths = await _ask(lambda _: httpx.Response(401), 5, tmp_path, monkeypatch)
    assert sent[-1]["error"]["code"] == -32603
    assert paths[-1].endswith("/cancel")


async def test_read_dots_reminders_bounded_across_restart(app_instance, monkeypatch):
    router = app_instance.state.router
    task, _ = await router.assign_task("mausbot", "dots", "t", "i", wake_target=False)
    remind = AsyncMock(side_effect=[TimeoutError(), True])
    monkeypatch.setattr(router.bridges["dots"], "remind", remind)
    router.dots_reply_windows = (0.01, 60, 60)
    await router.list_tasks_for_agent("dots", "sent")
    assert not router._reply_jobs
    await router.list_tasks_for_agent("dots")
    job = router._reply_jobs[task.id]
    await router.list_tasks_for_agent("dots")
    assert router._reply_jobs[task.id] is job
    await router.repository.log_event(event_type="mcp_listed", source_agent="dots",
                                      payload_json={"ids": [task.id]})
    for _ in range(100):
        if any(e.event_type == "dots_reminder" for e in await router.repository.list_events()):
            break
        await asyncio.sleep(0.01)
    assert remind.await_count == 1
    await router.close()
    router.dots_reply_windows = (60, 0.01, 0.01)
    await router.restore_dots_watches()
    await asyncio.wait_for(router._reply_jobs[task.id], 3)
    assert [call.args[0].id for call in remind.await_args_list] == [task.id, task.id]
    assert (await router.repository.get_task(task.id)).status == "failed"


@pytest.mark.parametrize("stop", ["reply", "cancel"])
async def test_dots_progress_defers_reminder_then_close(app_instance, monkeypatch, stop):
    router = app_instance.state.router
    task, _ = await router.assign_task("mausbot", "dots", "t", "i", wake_target=False)
    remind = AsyncMock()
    monkeypatch.setattr(router.bridges["dots"], "remind", remind)
    router.dots_reply_windows = (0.5, 1, 1)
    await router.list_tasks_for_agent("dots")
    job = router._reply_jobs[task.id]
    await asyncio.sleep(0.25)
    await router.report_progress(task.id, "dots", "Checking")
    await asyncio.sleep(0.32)
    if stop == "reply":
        await router.submit_task(task.id, "dots", "done")
    else:
        await router.cancel_task(task.id)
    await asyncio.wait_for(job, 2)
    remind.assert_not_awaited()

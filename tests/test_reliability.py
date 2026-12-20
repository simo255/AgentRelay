"""Task privacy, wake-up retries, cleanup of old data and chats during a restart."""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import update

from agentRelay.acp import ACPGateway, ACPSessionStore
from agentRelay.api.routes_tasks import wait_for_task
from agentRelay.core.agents import AGENTS
from agentRelay.core.schemas import DispatchResult
from agentRelay.db.models import Delivery, EventLog, Task, utc_now
from agentRelay.main import create_app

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


async def _until(check, seconds=5.0):
    async with asyncio.timeout(seconds):
        while not (found := await check()):
            await asyncio.sleep(0.01)
    return found


async def _retries_done(router) -> None:
    async def none_left():
        return not await router.repository.deliveries("wake")

    await _until(none_left)


async def test_failed_dots_wake_is_retried(app_instance, monkeypatch) -> None:
    router = app_instance.state.router
    router.wake_retry_delays = (0.01, 0.01, 0.01)
    wake = _flaky_wake(app_instance, monkeypatch, [False, False, True])
    task, _ = await router.assign_task("mausbot", "dots", "t", "i")
    assert task.status == "queued"

    async def woken():
        return (await router.repository.get_task(task.id)).status == "dispatched"

    await _until(woken)
    assert wake.await_count == 3
    assert (await router.repository.get_task(task.id)).status == "dispatched"


async def test_retries_give_up(app_instance, monkeypatch) -> None:
    router = app_instance.state.router
    router.wake_retry_delays = (0.01, 0.01)
    wake = _flaky_wake(app_instance, monkeypatch, [False] * 3)
    await router.assign_task("mausbot", "dots", "t", "i")
    await _retries_done(router)

    async def three():
        return wake.await_count == 3

    await _until(three)
    await asyncio.sleep(0.05)
    assert wake.await_count == 3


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
    await asyncio.sleep(0.25)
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


async def _ask(
    handler, timeout_sec: float, tmp_path, monkeypatch, refused=0
) -> tuple[list[dict], list[str]]:
    """Run one chat turn against a fake server. `handler` answers the wait requests."""
    monkeypatch.setattr("agentRelay.acp.gateway.RECONNECT_DELAY", 0.01)
    sent, paths = [], []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/wait"):
            return handler(request)
        if paths.count("/api/tasks") <= refused:
            raise httpx.ConnectError("refused")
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


async def test_message_waits_for_a_restarting_server(tmp_path, monkeypatch) -> None:
    def reply(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "t1", "status": "completed", "result": "hello"})

    sent, paths = await _ask(reply, 5, tmp_path, monkeypatch, refused=2)
    assert sent[-2]["params"]["update"]["content"]["text"] == "hello"
    assert paths.count("/api/tasks") == 3

    monkeypatch.setattr("agentRelay.acp.gateway.RESTART_WAIT_SEC", 0.05)
    sent, _ = await _ask(reply, 5, tmp_path, monkeypatch, refused=10**6)
    assert sent[-1]["error"]["code"] == -32603


async def test_cancel_stops_waiting_for_a_server(tmp_path) -> None:
    gateway = ACPGateway("http://relay", "t", "muse", 5, ACPSessionStore(path=tmp_path / "s.json"))
    gateway._cancel_requested.add("sid")

    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        with pytest.raises(asyncio.CancelledError):
            await gateway._post_when_up(http, "sid", "/api/tasks")


async def test_a_slow_wake_does_not_delay_another(app_instance, monkeypatch) -> None:
    router = app_instance.state.router
    router.wake_retry_delays = (0.01, 60)
    release, tries = asyncio.Event(), {}

    async def wake(task):
        tries[task.title] = tries.get(task.title, 0) + 1
        ok = tries[task.title] > 1
        if ok and task.title == "slow":
            await release.wait()
        return DispatchResult(
            task_id=task.id, agent_id="dots", delivered=ok,
            status="dispatched" if ok else "queued", delivery_method="test")

    monkeypatch.setattr(app_instance.state.bridges["dots"], "wake", wake)
    slow, _ = await router.assign_task("mausbot", "dots", "slow", "i")

    async def slow_started():
        return tries["slow"] == 2

    await _until(slow_started)
    fast, _ = await router.assign_task("mausbot", "dots", "fast", "i")

    async def is_dispatched():
        return (await router.repository.get_task(fast.id)).status == "dispatched"

    await _until(is_dispatched)
    assert (await router.repository.get_task(slow.id)).status == "queued"
    release.set()
    await _retries_done(router)


async def test_finished_messages_keep_nothing_in_memory(app_instance) -> None:
    router = app_instance.state.router
    for _ in range(5):
        task, _ = await router.assign_task("mausbot", "duet", "t", "i", notify_origin=False)
        await router.submit_task(task.id, "duet", "done")
    assert not router._task_locks


async def test_cancelled_requests_do_not_block_the_database(app_instance) -> None:
    repo = app_instance.state.repository
    async with app_instance.state.engine.connect() as conn:
        assert (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar() == "wal"
    for pause in range(20):
        jobs = [asyncio.create_task(repo.create_task("dots", "duet", "t", "i")) for _ in range(5)]
        await asyncio.sleep(pause / 1000)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
    async with asyncio.timeout(5):
        assert await repo.create_task("dots", "duet", "last", "i")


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
    repo = router.repository
    task, _ = await router.assign_task("mausbot", "dots", "t", "i", wake_target=False)
    remind = AsyncMock(side_effect=[TimeoutError(), True])
    monkeypatch.setattr(router.bridges["dots"], "remind", remind)
    router.reply_windows = (0.01, 60, 60)
    await router.list_tasks_for_agent("dots", "sent")
    assert not await repo.deliveries("reply")
    await router.list_tasks_for_agent("dots")

    async def reminded():
        return any(e.event_type == "dots_reminder" for e in await repo.list_events())

    await _until(reminded)
    # Reading again neither adds a watch nor gives the reminder back.
    await router.list_tasks_for_agent("dots")
    (row,) = await repo.deliveries("reply")
    assert row.attempt == 1 and remind.await_count == 1
    await router.close()
    async with app_instance.state.session_factory() as session:
        (await session.get(Delivery, (task.id, "reply"))).due_at = utc_now()
        await session.commit()
    router.reply_windows = (60, 0.01, 0.01)
    router.close_margin_sec = -AGENTS["dots"].chat_timeout_sec
    await router.start()

    async def closed():
        return (await repo.get_task(task.id)).status == "failed"

    await _until(closed)
    assert [call.args[0].id for call in remind.await_args_list] == [task.id, task.id]
    # Dots was only slow, so its answer is still saved.
    done = await router.submit_task(task.id, "dots", "late answer")
    assert done.status == "completed" and done.result == "late answer"


async def test_dots_is_not_closed_before_its_chat(app_instance, monkeypatch):
    router = app_instance.state.router
    monkeypatch.setattr(router.bridges["dots"], "remind", AsyncMock(return_value=True))
    router.reply_windows = (0.01, 0.01, 0.01)
    task, _ = await router.assign_task("mausbot", "dots", "t", "i", wake_target=False)
    await router.list_tasks_for_agent("dots")

    async def last_window():
        rows = await router.repository.deliveries("reply")
        return rows and rows[0].attempt == 2 and rows[0]

    row = await _until(last_window)
    wait = (row.due_at - task.created_at.replace(tzinfo=None)).total_seconds()
    assert wait >= AGENTS["dots"].chat_timeout_sec


async def test_failed_wake_is_retried_after_a_restart(test_settings):
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        task, result = await app.state.router.assign_task("mausbot", "dots", "t", "i")
        assert not result.delivered
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        (row,) = await app.state.repository.deliveries("wake")
        assert row.task_id == task.id and row.attempt == 0


@pytest.mark.parametrize("stop", ["reply", "cancel"])
async def test_dots_progress_defers_reminder_then_close(app_instance, monkeypatch, stop):
    router = app_instance.state.router
    task, _ = await router.assign_task("mausbot", "dots", "t", "i", wake_target=False)
    remind = AsyncMock()
    monkeypatch.setattr(router.bridges["dots"], "remind", remind)
    router.reply_windows = (0.5, 1, 1)
    await router.list_tasks_for_agent("dots")
    await asyncio.sleep(0.25)
    await router.report_progress(task.id, "dots", "Checking")
    await asyncio.sleep(0.32)
    if stop == "reply":
        await router.submit_task(task.id, "dots", "done")
    else:
        await router.cancel_task(task.id)
    assert not await router.repository.deliveries()
    await asyncio.sleep(0.6)
    remind.assert_not_awaited()


async def test_stopping_server_asks_a_waiting_chat_to_try_again(app_instance) -> None:
    router = app_instance.state.router
    task, _ = await router.assign_task("mausbot", "duet", "t", "i", notify_origin=False)
    waiting = asyncio.create_task(wait_for_task(task.id, 60, router))
    while not router.event_bus._subscribers:
        await asyncio.sleep(0)
    waiting.cancel("graceful shutdown exceeded")
    with pytest.raises(HTTPException) as error:
        await waiting
    assert error.value.status_code == 503


@pytest.mark.parametrize("error, tries", [(httpx.ConnectError, 2), (httpx.ReadTimeout, 1)])
async def test_mausbot_is_woken_again_only_if_it_got_nothing(
    app_instance, monkeypatch, error, tries
) -> None:
    router, bridge = app_instance.state.router, app_instance.state.bridges["mausbot"]
    router.wake_retry_delays = (0.01,)
    bridge.webhook_url = "http://127.0.0.1:1/hooks/a/b"
    calls = []

    async def post(_payload):
        calls.append(1)
        if len(calls) == 1:
            raise error("down")
        return True

    monkeypatch.setattr(bridge, "_post_webhook", post)
    task, _ = await router.assign_task("dots", "mausbot", "t", "i")
    await _retries_done(router)
    if tries == 2:
        async def is_dispatched():
            return (await router.repository.get_task(task.id)).status == "dispatched"

        await _until(is_dispatched)
    assert len(calls) == tries

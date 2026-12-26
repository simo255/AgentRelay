"""Messages survive a restart, and an agent never receives those of another."""

import asyncio
import json
import socket
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event

from agentRelay.auth import AuthenticatedPrincipal
from agentRelay.bridges import muse_direct
from agentRelay.bridges.gemini_bridge import GeminiDirect
from agentRelay.bridges.muse_direct import MuseDirect
from agentRelay.core.agents import GEMINI_NOT_STOPPED
from agentRelay.core.router import CANCELLED
from agentRelay.main import create_app

ADMIN = AuthenticatedPrincipal("admin", is_admin=True)


@pytest.fixture
def web(client, monkeypatch):
    """Accept every callback address and record what is sent to it."""
    posts = []
    real = httpx.AsyncClient.post
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))])

    async def post(self, url, **options):
        if str(url).startswith("/"):
            return await real(self, url, **options)
        body = json.loads(options["content"])
        if "data" in body:
            host = (options.get("headers") or {}).get("Host")
            logical_url = str(httpx.URL(url).copy_with(host=host)) if host else str(url)
            posts.append((logical_url, body["data"]["instructions"]))
        return httpx.Response(200, json={k: body[k] for k in body if k == "challenge"},
                              request=httpx.Request("POST", url))

    async def call(token, method, **params):
        response = await client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
        }, headers={"Authorization": f"Bearer {token}"})
        return response.json()

    async def subscribe(token, agent=None, url="https://a.example/cb"):
        return await call(
            token, "events/subscribe", name="task.assigned",
            arguments={"to_agent": agent} if agent else {},
            delivery={"mode": "webhook", "url": url, "secret": "whsec_c2VjcmV0"})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    return SimpleNamespace(posts=posts, call=call, subscribe=subscribe)


@pytest.mark.parametrize("agent", ["dots", "chatgpt", "*", "nobody"])
async def test_an_agent_cannot_subscribe_to_the_messages_of_another(web, app_instance, agent):
    assert "error" in await web.subscribe("duet-only-token", agent)
    await app_instance.state.router.assign_task("mausbot", "dots", "t", "private")
    assert web.posts == []


async def test_an_agent_subscribes_to_its_own_messages(web, app_instance):
    manager = app_instance.state.mcp_event_manager
    own = (await web.subscribe("duet-only-token"))["result"]["id"]
    assert manager.subscriptions[own].to_agent == "duet"
    assert "result" in await web.subscribe("dots-only-token", "chatgpt")
    assert "result" in await web.subscribe("test-secret-token", "muse")
    # Nor can it remove the subscription of another.
    for token, removed in (("dots-only-token", False), ("duet-only-token", True)):
        reply = await web.call(token, "events/unsubscribe", id=own)
        assert reply["result"]["unsubscribed"] is removed


async def test_renewed_or_expired_subscriptions_do_not_wake_twice(web, app_instance):
    state = app_instance.state
    manager = state.mcp_event_manager
    await web.subscribe("dots-only-token", url="https://old.example/cb")
    next(iter(manager.subscriptions.values())).refresh_before = "2020-01-01T00:00:00Z"
    assert not manager.has_active_session
    await web.subscribe("dots-only-token")
    await web.subscribe("dots-only-token")
    assert len(manager.subscriptions) == 1
    _, result = await state.router.assign_task("mausbot", "dots", "t", "once")
    assert result.delivered and web.posts == [("https://a.example/cb", "once")]


async def _until(check, seconds=5.0):
    async with asyncio.timeout(seconds):
        while not (found := await check()):
            await asyncio.sleep(0.01)
    return found


async def _closed(repo, task_id):
    async def closed():
        task = await repo.get_task(task_id)
        return task.status in {"completed", "failed"} and task
    return await _until(closed)


async def _muse_task(app, text="Hello"):
    task, _ = await app.state.router.assign_task(
        "mausbot", "muse", "t", text, notify_origin=False, caller_principal=ADMIN)
    return task


def _muse(app, **methods):
    state = app.state
    worker = state.router.muse_direct = MuseDirect(state.router, state.roster, "/x", state.files)
    for name, method in methods.items():
        setattr(worker, name, method)
    return worker


async def test_sent_muse_message_is_recovered_after_a_restart(test_settings, monkeypatch):
    monkeypatch.setattr(muse_direct, "RESUME_DELAYS", (0, 0))
    reading = asyncio.Event()
    lines = [b'{"ready":true,"sessionId":"s1"}']

    async def readline():
        if lines:
            return lines.pop()
        reading.set()
        await asyncio.Future()

    process = SimpleNamespace(
        stdin=SimpleNamespace(write=lambda _: None, close=lambda: None),
        stdout=SimpleNamespace(readline=readline), wait=AsyncMock(return_value=0))
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        _muse(app, _open=AsyncMock(return_value=process))
        task = await _muse_task(app)
        await asyncio.wait_for(reading.wait(), 5)

    app = create_app(test_settings)
    # The reply is not finished at the first try.
    worker = _muse(app, _open=AsyncMock(), _recover=AsyncMock(side_effect=[None, "42"]))
    async with app.router.lifespan_context(app):
        done = await _closed(app.state.repository, task.id)
        assert done.status == "completed" and done.result == "42"
        assert worker._recover.await_args.args[0]["sessionId"] == "s1"
        worker._open.assert_not_awaited()
        assert not await app.state.repository.deliveries()


@pytest.mark.parametrize("private", [True, False])
async def test_unsent_muse_message_continues_after_a_crash(test_settings, private):
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        repo = app.state.repository
        task = await repo.create_task(
            "mausbot", "muse", "t", "Hello", notify_origin=False, muse_direct=True)
        assert await repo.claim_muse(task.id)
        if private:
            await repo.note_delivery(task.id, {"private": True})

    app = create_app(test_settings)
    turn = AsyncMock()
    _muse(app, _turn=turn)
    async with app.router.lifespan_context(app):
        repo = app.state.repository
        if private:
            async def started():
                return turn.await_count == 1
            await _until(started)
        # A group message must not enter the private chat, so it goes to the inbox.
        assert len(await repo.list_tasks(agent_id="muse")) == (not private)
        assert turn.await_count == private


@pytest.mark.parametrize("sent", [True, False])
async def test_gemini_message_after_a_crash(test_settings, tmp_path, monkeypatch, sent):
    asked = []
    monkeypatch.setattr(GeminiDirect, "_deliver", lambda self, text: asked.append(text) or "OK")
    session = tmp_path / "gemini.json"
    session.write_text("{}", encoding="utf-8")
    test_settings.gemini_session_path = str(session)
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        repo = app.state.repository
        task = await repo.create_task("dots", "gemini", "t", "Hello")
        await repo.add_delivery(task.id, "worker")
        if sent:
            await repo.transition_task_status(task.id, {"queued"}, "in_progress")
            await repo.note_delivery(task.id, {"sent": True})

    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        done = await _closed(app.state.repository, task.id)
        assert done.status == ("failed" if sent else "completed")
        assert len(asked) == (not sent)


async def test_cancelled_gemini_request_keeps_its_turn(app_instance):
    router = app_instance.state.router
    running, peak, order = 0, 0, []
    started, release = threading.Event(), threading.Event()

    def deliver(prompt):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        order.append(prompt[:5])
        started.set()
        release.wait(5)
        running -= 1
        return "OK"

    direct = router.gemini_direct = GeminiDirect(router, "unused")
    direct._deliver = deliver
    repo = router.repository
    first = await repo.create_task("mausbot", "gemini", "t", "first")
    second = await repo.create_task("mausbot", "gemini", "t", "second")
    direct.start(first)
    await asyncio.to_thread(started.wait, 5)
    # Only a message that Gemini received gets the warning that it may still finish.
    assert (await router.cancel_task(first.id)).error_message == GEMINI_NOT_STOPPED
    waiting = await repo.create_task("mausbot", "gemini", "t", "waiting")
    direct.start(waiting)
    await asyncio.sleep(0)
    assert (await router.cancel_task(waiting.id)).error_message == CANCELLED
    direct.start(second)
    await asyncio.sleep(0.1)
    assert order == ["first"] and direct.slot.locked()
    release.set()
    assert (await _closed(repo, second.id)).status == "completed"
    assert peak == 1 and not direct.slot.locked()


async def test_list_tasks_for_dots_batches_deliveries_in_three_queries(app_instance):
    router = app_instance.state.router
    repo = app_instance.state.repository
    sync_engine = app_instance.state.engine.sync_engine
    await router.close()

    # Empty listing should skip both drop_deliveries and add_deliveries (0 write statements).
    empty_queries: list[str] = []

    def record_empty(_conn, _cursor, statement, _params, _context, _executemany):
        empty_queries.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record_empty)
    try:
        assert await router.list_tasks_for_agent("dots") == []
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_empty)
    assert len(empty_queries) == 1
    assert empty_queries[0].lstrip().upper().startswith("SELECT")

    # Create 25 pending Dots tasks.
    created_ids = []
    for i in range(25):
        task = await repo.create_task("mausbot", "dots", f"t{i}", f"body {i}", notify_origin=False)
        created_ids.append(task.id)

    # First poll: 1 SELECT + 1 DELETE (drop_deliveries) + 1 INSERT (add_deliveries) = 3 statements.
    first_queries: list[str] = []

    def record_first(_conn, _cursor, statement, _params, _context, _executemany):
        first_queries.append(statement)

    router._planned.clear()
    event.listen(sync_engine, "before_cursor_execute", record_first)
    try:
        listed = await router.list_tasks_for_agent("dots")
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_first)

    assert len(listed) == 25
    assert len(first_queries) <= 3
    assert router._planned.is_set()
    deliveries = await repo.deliveries("reply")
    assert {d.task_id for d in deliveries} == set(created_ids)

    # Second poll: all 25 reply deliveries already exist; still <= 3 statements and _planned unset.
    second_queries: list[str] = []

    def record_second(_conn, _cursor, statement, _params, _context, _executemany):
        second_queries.append(statement)

    router._planned.clear()
    event.listen(sync_engine, "before_cursor_execute", record_second)
    try:
        listed_again = await router.list_tasks_for_agent("dots")
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_second)

    assert len(listed_again) == 25
    assert len(second_queries) <= 3
    assert not router._planned.is_set()


async def test_add_deliveries_and_drop_deliveries_empty_and_duplicate_guards(app_instance):
    repo = app_instance.state.repository
    sync_engine = app_instance.state.engine.sync_engine
    await app_instance.state.router.close()

    queries: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _executemany):
        queries.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        assert await repo.add_deliveries([], "reply") == 0
        await repo.drop_deliveries("wake", [])
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)
    assert queries == []

    t1 = await repo.create_task("mausbot", "dots", "t1", "body 1")
    t2 = await repo.create_task("mausbot", "dots", "t2", "body 2")
    assert await repo.add_deliveries([t1.id, t1.id], "reply") == 1
    assert await repo.add_deliveries([t1.id, t2.id], "reply") == 1
    assert await repo.add_deliveries([t1.id, t2.id], "reply") == 0


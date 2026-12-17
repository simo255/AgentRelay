"""A chat message must not stay open when the gateway that waits for it is gone."""

import asyncio
import json
import sys
from datetime import timedelta

import pytest
from sqlalchemy import update
from test_openbot import run_server, wait_for

from agentRelay import main
from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.db.models import Task, utc_now


async def test_input_end_and_signal_together_close_the_message(client, app_instance, tmp_path):
    out = []

    async def write(obj):
        out.append(obj)

    real = app_instance.state.router.cancel_task

    async def slow_cancel(*args):
        await asyncio.sleep(0.2)
        return await real(*args)

    app_instance.state.router.cancel_task = slow_cancel
    gateway = ACPGateway(
        base_url="http://testserver", token="test-secret-token", default_target="duet",
        session_store=ACPSessionStore(tmp_path / "s.json"), write_line=write)
    await gateway.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "/"}}, client)
    await gateway.handle_message({"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": {
        "sessionId": out[-1]["result"]["sessionId"],
        "prompt": [{"type": "text", "text": "hi"}]}}, client)
    repo = app_instance.state.repository

    async def waiting():
        session = next(iter(gateway.store.sessions.values()))
        return session.active_task_id

    task_id = await wait_for(waiting)
    first = asyncio.create_task(gateway._stop_turns())
    await asyncio.sleep(0.05)
    await asyncio.gather(first, gateway._stop_turns())
    assert (await repo.get_task(task_id)).status == "failed"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM")
async def test_sigterm_closes_the_message(app_instance, tmp_path):
    port, stop = await run_server(app_instance)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agentRelay.acp", "--target", "duet",
        "--base-url", f"http://127.0.0.1:{port}", "--token", "test-secret-token",
        "--sessions-path", str(tmp_path / "s.json"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

    async def rpc(number, method, **params):
        line = {"jsonrpc": "2.0", "id": number, "method": method, "params": params}
        process.stdin.write(json.dumps(line).encode() + b"\n")
        await process.stdin.drain()

    try:
        await rpc(1, "session/new", cwd="/")
        session = json.loads(await asyncio.wait_for(process.stdout.readline(), 20))
        await rpc(2, "session/prompt", sessionId=session["result"]["sessionId"],
                  prompt=[{"type": "text", "text": "hi"}])
        repo = app_instance.state.repository
        (task,) = await wait_for(repo.list_tasks)
        await asyncio.sleep(0.5)
        process.terminate()  # The input stays open, as when a process is stopped from outside.
        await asyncio.wait_for(process.wait(), 5)
        assert (await repo.get_task(task.id)).status == "failed"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await stop()


async def test_server_closes_old_chat_messages_only(app_instance, monkeypatch):
    state = app_instance.state
    repo, router = state.repository, state.router

    async def message(hours, **kwargs):
        options = {"notify_origin": False, **kwargs}
        task = await repo.create_task("mausbot", "duet", "t", "i", **options)
        async with state.session_factory() as session:
            await session.execute(update(Task).where(Task.id == task.id).values(
                created_at=utc_now() - timedelta(hours=hours)))
            await session.commit()
        return task.id

    old, recent = await message(3, app="openbot"), await message(1)
    other = await message(3, notify_origin=True)  # Not a chat: nobody stopped waiting for it.
    job = asyncio.create_task(main.close_abandoned_chats(router))

    async def closed():
        return (await repo.get_task(old)).status == "failed"

    await wait_for(closed)
    job.cancel()
    assert [(await repo.get_task(i)).status for i in (recent, other)] == ["queued", "queued"]
    # The agent can still answer later.
    assert (await router.submit_task(old, "duet", "late")).status == "completed"

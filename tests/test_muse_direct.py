import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agentRelay.auth import AuthenticatedPrincipal
from agentRelay.bridges.muse_direct import (
    APPROVAL,
    FAILURES,
    NO_CREDITS,
    NOTES,
    MuseDirect,
    approval_note,
)


@pytest.fixture
def direct(app_instance):
    state = app_instance.state
    worker = MuseDirect(state.router, state.roster, "/unused", state.files)
    state.router.muse_direct = worker
    return worker


async def send(worker, wake=True):
    task, _ = await worker.router.assign_task(
        "mausbot", "muse", "Test", "Hello", notify_origin=False, wake_target=wake,
        caller_principal=AuthenticatedPrincipal("admin", is_admin=True),
    )
    return task


def process(*lines):
    return SimpleNamespace(
        stdin=Mock(drain=AsyncMock()),
        stdout=SimpleNamespace(readline=AsyncMock(side_effect=lines)),
        wait=AsyncMock(return_value=0),
        returncode=0,
    )


async def test_direct_owns_task_from_insert_and_sends_once(direct):
    router = direct.router
    proc = process(b'{"ready":true}', b'{"answer":"OK"}')
    direct._open = AsyncMock(return_value=proc)
    task = await send(direct, False)
    assert await router.repository.gateway_signal("muse") == (0, None)
    assert await router.list_tasks_for_agent("muse") == []
    await asyncio.gather(router.dispatch(task), router.dispatch(task))
    await asyncio.gather(*direct.jobs.values())
    assert (await router.repository.get_task(task.id)).result == "OK"
    proc.stdin.write.assert_called_once()
    assert await router.repository.gateway_signal("muse") == (0, None)


@pytest.mark.parametrize("group", [True, False])
async def test_fallback_before_send(direct, group, monkeypatch):
    proc = process(b'{"error":"connect"}')
    direct._open = AsyncMock(return_value=proc)
    if group:
        monkeypatch.setattr(direct.roster, "live_scope", lambda _: "group")
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    assert await direct.router.repository.gateway_signal("muse") == (1, task.id)
    assert len(await direct.router.list_tasks_for_agent("muse")) == 1
    assert direct._open.await_count == int(not group)
    proc.stdin.write.assert_not_called()


async def test_uncertain_delivery_never_replayed(direct):
    proc = process(b'{"ready":true}', b'')
    direct._open = AsyncMock(return_value=proc)
    direct._recover = AsyncMock(return_value=None)
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    assert (await direct.router.repository.get_task(task.id)).status == "failed"
    direct._recover.assert_awaited_once()
    assert await direct.router.repository.gateway_signal("muse") == (0, None)
    proc.stdin.write.assert_called_once()


async def test_cancel_before_ready(direct):
    proc = process()
    proc.stdout.readline = asyncio.Event().wait
    direct._open = AsyncMock(return_value=proc)
    task = await send(direct)
    await direct.router.cancel_task(task.id)
    await asyncio.gather(*direct.jobs.values(), return_exceptions=True)
    proc.stdin.write.assert_not_called()
    assert await direct.router.repository.gateway_signal("muse") == (0, None)


async def test_burst_keeps_one_process_and_matches_replies(direct):
    ready = asyncio.Event()
    entered = asyncio.Event()

    first = process(b'{"ready":true}', b'{"answer":"first"}')
    second = process(b'{"ready":true}', b'{"answer":"second"}')

    async def launch(unit):
        if not entered.is_set():
            entered.set()
            await ready.wait()
            return first
        return second

    direct._open = AsyncMock(side_effect=launch)
    a = await send(direct)
    await asyncio.wait_for(entered.wait(), 2)
    b = await send(direct)
    assert direct._open.await_count == 1
    ready.set()
    await asyncio.gather(*direct.jobs.values())
    assert (await direct.router.repository.get_task(a.id)).result == "first"
    assert (await direct.router.repository.get_task(b.id)).result == "second"


async def test_next_message_does_not_wait_for_the_usage_read(direct):
    reading = asyncio.Event()

    async def slow_read():
        reading.set()
        await asyncio.Event().wait()

    direct.router.bridges["muse"].refresh_quota = slow_read
    direct._open = AsyncMock(side_effect=[
        process(b'{"ready":true}', b'{"answer":"first"}'),
        process(b'{"ready":true}', b'{"answer":"second"}'),
    ])
    tasks = [await send(direct), await send(direct)]
    await asyncio.wait_for(asyncio.gather(*direct.jobs.values()), 5)
    await asyncio.wait_for(reading.wait(), 2)
    assert [(await direct.router.repository.get_task(t.id)).result for t in tasks] == [
        "first", "second"]
    await direct.close()
    assert not direct.background


async def test_status_reaches_the_chat_and_approval_alerts_once(direct):
    repo = direct.router.repository
    direct.on_approval = AsyncMock()
    proc = process(
        b'{"ready":true}', b'{"progress":"working","text":"is working"}',
        b'{"progress":"working","text":"Checking weather"}',
        b'{"progress":"needs_approval","text":"Needs approval"}',
        b'{"progress":"responding","text":""}', b'{"answer":"Sunny"}',
    )
    direct._open = AsyncMock(return_value=proc)
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    assert await repo.progress_notes(task.id) == [
        "Muse is working", "Checking weather", NOTES[APPROVAL], "Muse is working"]
    assert (await repo.get_task(task.id)).result == "Sunny"
    direct.on_approval.assert_awaited_once()


async def test_status_never_hides_what_muse_wrote(direct):
    repo = direct.router.repository
    task = await repo.create_task("mausbot", "muse", "Test", "Hello")
    await direct.router.report_progress(task.id, "muse", "Comparing three flights")
    shown = []
    for code in ("working", APPROVAL, "working"):
        direct.activity = code
        await direct._status(task, "is working", shown)
    assert await repo.progress_notes(task.id) == [
        "Comparing three flights", NOTES[APPROVAL], "Muse is working"]


@pytest.mark.parametrize("code, quota", [(APPROVAL, False), (NO_CREDITS, True)])
async def test_failure_says_what_blocked_muse(direct, code, quota):
    proc = process(b'{"ready":true}', b'{"progress":"%s"}' % code.encode(), b'{"error":"message"}')
    direct._open = AsyncMock(return_value=proc)
    direct._recover = AsyncMock(return_value=None)
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    assert (await direct.router.repository.get_task(task.id)).error_message == FAILURES[code]
    assert direct.router.bridges["muse"].out_of_credits is quota
    proc.stdin.write.assert_called_once()


async def test_approval_detail_reaches_the_chat(direct):
    repo = direct.router.repository
    direct.on_approval = AsyncMock()
    proc = process(
        b'{"ready":true}',
        b'{"progress":"needs_approval","text":"Allow api.github.com"}',
        b'{"answer":"Done"}',
    )
    direct._open = AsyncMock(return_value=proc)
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    assert await repo.progress_notes(task.id) == [approval_note("Allow api.github.com")]
    direct.on_approval.assert_awaited_once()
    assert direct.on_approval.await_args.args[1] == "Allow api.github.com"


async def test_stop_asks_muse_to_cancel_the_turn(direct):
    hung = asyncio.Event()
    proc = process()
    reads = [b'{"ready":true,"sessionId":"s1"}']

    async def readline():
        if reads:
            return reads.pop(0)
        hung.set()
        await asyncio.Future()

    proc.stdout.readline = readline
    direct._open = AsyncMock(return_value=proc)
    direct._recover = AsyncMock(return_value="should not recover")
    task = await send(direct)
    await asyncio.wait_for(hung.wait(), 2)
    await direct.router.cancel_task(task.id)
    await asyncio.gather(*direct.jobs.values(), return_exceptions=True)
    writes = [call.args[0] for call in proc.stdin.write.call_args_list]
    assert b'{"cancel":true}\n' in writes
    direct._recover.assert_not_awaited()
    assert (await direct.router.repository.get_task(task.id)).status == "failed"


async def test_finished_reply_is_recovered_without_resending(direct):
    proc = process(b'{"ready":true,"sessionId":"s1"}', b"")
    direct._open = AsyncMock(return_value=proc)
    direct._recover = AsyncMock(return_value="From history")
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    saved = await direct.router.repository.get_task(task.id)
    assert saved.status == "completed" and saved.result == "From history"
    proc.stdin.write.assert_called_once()
    direct._recover.assert_awaited_once()

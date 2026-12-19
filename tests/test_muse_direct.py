import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agentRelay.auth import AuthenticatedPrincipal
from agentRelay.bridges.muse_direct import MuseDirect


@pytest.fixture
def direct(app_instance):
    state = app_instance.state
    worker = MuseDirect(state.router, state.roster, "/unused")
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
        stdin=Mock(), stdout=SimpleNamespace(readline=AsyncMock(side_effect=lines)),
        wait=AsyncMock(return_value=0),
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
    task = await send(direct)
    await asyncio.gather(*direct.jobs.values())
    assert (await direct.router.repository.get_task(task.id)).status == "failed"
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

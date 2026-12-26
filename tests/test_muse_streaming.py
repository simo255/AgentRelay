"""Tests for live Meta Muse response streaming through AgentRelay and ACP."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx

from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.bridges.muse_direct import MuseDirect


class _FakeStdout:
    def __init__(self, lines: list[dict]) -> None:
        self._lines = [json.dumps(item).encode() + b"\n" for item in lines]

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


async def test_muse_direct_forwards_deltas_before_final_answer(tmp_path: Path) -> None:
    router = SimpleNamespace(append_stream=AsyncMock())
    direct = MuseDirect(router, SimpleNamespace(channels={}), str(tmp_path / "ws.cjs"), None)
    task = SimpleNamespace(id="t-stream-1")
    proc = SimpleNamespace(
        stdout=_FakeStdout(
            [
                {"ready": True, "sessionId": "s1"},
                {"ack": True},
                {"delta": "Hello "},
                {"delta": ""},
                {"delta": "world"},
                {"answer": "Hello world", "files": 0},
            ]
        )
    )
    answer = await direct._answer(task, proc)
    assert answer == "Hello world"
    assert [c.args for c in router.append_stream.await_args_list] == [
        ("t-stream-1", "Hello "),
        ("t-stream-1", "world"),
    ]


async def test_stream_endpoint_returns_chunks_and_completion(
    client: httpx.AsyncClient, app_instance
) -> None:
    router = app_instance.state.router
    task, _ = await router.assign_task(
        "mausbot", "muse", "Stream", "Say hi", wake_target=False, notify_origin=False
    )
    headers = {"Authorization": "Bearer test-secret-token"}

    waiter = asyncio.create_task(
        client.get(f"/api/tasks/{task.id}/stream", params={"offset": 0, "wait": 5}, headers=headers)
    )
    await asyncio.sleep(0.05)
    await router.append_stream(task.id, "First ")
    first = await waiter
    assert first.status_code == 200
    assert first.json() == {"text": "First ", "offset": 1, "done": False}

    await router.append_stream(task.id, "Second")
    await router.submit_task(task.id, "muse", "First Second")
    second = await client.get(
        f"/api/tasks/{task.id}/stream", params={"offset": 1, "wait": 0}, headers=headers
    )
    assert second.status_code == 200
    assert second.json() == {"text": "Second", "offset": 2, "done": True}


async def test_gateway_streams_muse_without_duplicating_exact_or_suffix(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    router = app_instance.state.router
    sent: list[dict] = []

    async def writer(obj: dict) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="muse",
        timeout_sec=30,
        session_store=ACPSessionStore(tmp_path / "muse_stream.json"),
        write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]

    async def run_case(req_id: int, streamed_parts: list[str], final_text: str) -> list[str]:
        before = len(sent)
        await gw.handle_message(
            {
                "id": req_id,
                "method": "session/prompt",
                "params": {"sessionId": sid, "prompt": "Go"},
            },
            client,
        )
        await asyncio.sleep(0.1)
        tasks = await router.repository.list_tasks(agent_id="muse", status="pending")
        task_id = tasks[0].id
        for part in streamed_parts:
            await router.append_stream(task_id, part)
            await asyncio.sleep(0.05)
        await router.submit_task(task_id, "muse", final_text)
        await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)
        return [
            m["params"]["update"]["content"]["text"]
            for m in sent[before:]
            if m.get("method") == "session/update"
            and m["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        ]

    # Exact match: no duplicate emitted at end.
    chunks_exact = await run_case(2, ["Hello ", "world"], "Hello world")
    assert "".join(chunks_exact) == "Hello world"

    # File link appended at the end: only the suffix is emitted.
    chunks_suffix = await run_case(
        3, ["Here is your image"], "Here is your image\n\n![img.png](https://relay.test/img.png)"
    )
    assert "".join(chunks_suffix) == "Here is your image\n\n![img.png](https://relay.test/img.png)"
    assert chunks_suffix[-1] == "\n\n![img.png](https://relay.test/img.png)"


async def test_muse_direct_dispatches_task_with_attachments(app_instance) -> None:
    from unittest.mock import Mock

    router = app_instance.state.router
    started = []
    fake_direct = SimpleNamespace(start=Mock(side_effect=lambda t: started.append(t.id)))
    router.muse_direct = fake_direct
    try:
        task, result = await router.assign_task(
            "mausbot",
            "muse",
            "Photo",
            "Look at this",
            notify_origin=False,
            muse_private=True,
            attachment_ids=["file123"],
        )
        assert result is not None
        assert result.delivery_method == "muse_ws"
        assert task.status == "dispatched"
        assert started == [task.id]
    finally:
        router.muse_direct = None

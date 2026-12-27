"""Tests for the Universal ACP Gateway and non-looping task wait/cancel API."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from agentRelay.acp import ACPGateway, ACPSessionStore


async def test_notify_origin_false_suppresses_mausbot_webhook(app_instance) -> None:
    router = app_instance.state.router
    mausbot_bridge = app_instance.state.bridges["mausbot"]
    mausbot_bridge.notify_task_completed = AsyncMock(return_value=None)

    task, _ = await router.assign_task(
        from_agent="mausbot",
        to_agent="dots",
        title="ACP turn",
        instructions="Say hi",
        wake_target=False,
        notify_origin=False,
    )
    await router.submit_task(
        task_id=task.id,
        agent_id="dots",
        result="Hi from Dots",
        status="completed",
    )
    mausbot_bridge.notify_task_completed.assert_not_called()


async def test_acp_gateway_end_to_end_continuity_and_persistence(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    mausbot_bridge = app_instance.state.bridges["mausbot"]
    mausbot_bridge.notify_task_completed = AsyncMock(return_value=None)
    router = app_instance.state.router

    sent: list[dict[str, Any]] = []
    sessions_file = tmp_path / "acp_sessions.json"

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer,
    )

    # 1. initialize
    await gw.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, client
    )
    init_res = sent[-1]["result"]
    assert init_res["protocolVersion"] == 1
    assert init_res["agentCapabilities"]["loadSession"] is True

    # 2. session/new
    await gw.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": "/tmp"}},
        client,
    )
    session_id = sent[-1]["result"]["sessionId"]
    assert session_id.startswith("acp_")

    # 3. session/prompt (Turn 1) + concurrent Dots task_submit
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Hello Dots"}],
            },
        },
        client,
    )
    # Wait briefly for task creation, then submit as dots
    for _ in range(20):
        tasks = await router.repository.list_tasks(agent_id="dots", status="pending")
        if tasks:
            break
        await asyncio.sleep(0.05)
    assert len(tasks) == 1
    assert tasks[0].notify_origin is False
    await router.submit_task(
        task_id=tasks[0].id,
        agent_id="dots",
        result="Hello MausBot!",
        status="completed",
    )
    await asyncio.gather(*list(gw._inflight_prompts.values()))

    updates = [m for m in sent if m.get("method") == "session/update"]
    assert updates[-1]["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    assert updates[-1]["params"]["update"]["content"]["text"] == "Hello MausBot!"
    replies = [m for m in sent if m.get("id") == 3]
    assert replies[-1]["result"]["stopReason"] == "end_turn"
    mausbot_bridge.notify_task_completed.assert_not_called()

    # 4. Duplicate request id is deduplicated
    before_count = len(sent)
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Hello Dots"}],
            },
        },
        client,
    )
    assert len(sent) == before_count + 1
    assert sent[-1]["result"]["stopReason"] == "end_turn"

    # 5. Restart gateway -> session/load restores history & continuity in Turn 2
    sent.clear()
    gw2 = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer,
    )
    await gw2.handle_message(
        {"jsonrpc": "2.0", "id": 10, "method": "session/load", "params": {"sessionId": session_id}},
        client,
    )
    assert sent[-1]["result"]["sessionId"] == session_id

    # A resumed Dot session must not replay earlier messages.
    await gw2.handle_message(
        {"jsonrpc": "2.0", "id": 20, "method": "session/prompt",
         "params": {"sessionId": session_id, "prompt": "Next question"}},
        client,
    )
    for _ in range(20):
        pending = await router.repository.list_tasks(agent_id="dots", status="pending")
        if pending:
            break
        await asyncio.sleep(0.05)
    assert [task.instructions for task in pending] == ["Next question"]
    # Taken before the reply: a finished turn is removed from the list.
    turn = gw2._inflight_prompts[session_id]
    await router.submit_task(task_id=pending[0].id, agent_id="dots", result="OK")
    await asyncio.wait_for(turn, timeout=2)

    # Switch target dynamically via session/set_config_option -> duet
    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "session/set_config_option",
            "params": {"sessionId": session_id, "configId": "model", "value": "duet"},
        },
        client,
    )
    assert gw2.store.get(session_id).target_agent == "duet"  # type: ignore[union-attr]

    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Follow up"}],
            },
        },
        client,
    )
    for _ in range(20):
        duet_tasks = await router.repository.list_tasks(agent_id="duet", status="pending")
        if duet_tasks:
            break
        await asyncio.sleep(0.05)
    assert len(duet_tasks) == 1
    # The agent has its own memory, so earlier messages are not sent again.
    assert duet_tasks[0].instructions == "Follow up"
    await router.submit_task(
        task_id=duet_tasks[0].id,
        agent_id="duet",
        result="Duet follow-up ok",
        status="completed",
    )
    await asyncio.gather(*list(gw2._inflight_prompts.values()))
    assert any(m.get("id") == 12 and m["result"]["stopReason"] == "end_turn" for m in sent)


async def test_acp_gateway_cancel_and_timeout(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    router = app_instance.state.router
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=0.3,
        session_store=ACPSessionStore(tmp_path / "acp_cancel.json"),
        write_line=writer,
    )
    await gw.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}}, client
    )
    sid = sent[-1]["result"]["sessionId"]

    # Timeout case
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Slow"}]},
        },
        client,
    )
    await asyncio.gather(*list(gw._inflight_prompts.values()))
    updates = [m for m in sent if m.get("method") == "session/update"]
    assert "Timed out" in updates[-1]["params"]["update"]["content"]["text"]

    # Cancel case
    sent.clear()
    gw.timeout_sec = 30.0
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Cancel me"}]},
        },
        client,
    )
    for _ in range(20):
        tasks = await router.repository.list_tasks(agent_id="dots", status="pending")
        if tasks:
            break
        await asyncio.sleep(0.05)
    await gw.handle_message(
        {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}},
        client,
    )
    await asyncio.gather(*list(gw._inflight_prompts.values()), return_exceptions=True)
    replies = [m for m in sent if m.get("id") == 3]
    assert replies[-1]["result"]["stopReason"] == "cancelled"


@pytest.mark.parametrize("target, seconds", [("dots", 900), ("muse", 1800), ("gemini", 900)])
def test_acp_default_wait(target, seconds, monkeypatch) -> None:
    from agentRelay.acp.__main__ import resolve_runtime_options
    from agentRelay.core.agents import AGENTS

    monkeypatch.delenv("ACP_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("ACP_ENV_FILE", raising=False)
    args, _, _ = resolve_runtime_options(["--target", target])
    assert args.timeout == AGENTS[target].chat_timeout_sec == seconds


def test_acp_cli_env_file_loading(tmp_path: Path, monkeypatch) -> None:
    from agentRelay.acp.__main__ import resolve_runtime_options

    monkeypatch.delenv("HUB_API_TOKEN", raising=False)
    monkeypatch.delenv("HUB_BASE_URL", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HUB_API_TOKEN=secret-from-file\nHUB_BASE_URL=http://127.0.0.1:8200\n",
        encoding="utf-8",
    )
    args, base_url, token = resolve_runtime_options(
        ["--target", "dots", "--env-file", str(env_file)]
    )
    assert args.target == "dots"
    assert base_url == "http://127.0.0.1:8200"
    assert token == "secret-from-file"

    import pytest

    with pytest.raises(SystemExit) as exc:
        resolve_runtime_options(["--version"])
    assert exc.value.code == 0


async def test_acp_gateway_strips_openmausbot_preamble(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    router = app_instance.state.router
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10.0,
        session_store=ACPSessionStore(tmp_path / "acp_preamble_sessions.json"),
        write_line=writer,
    )
    await gw.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "/tmp"}},
        client,
    )
    sid = sent[-1]["result"]["sessionId"]

    raw_preamble = (
        "You are a test assistant in OpenMausBot.\n"
        + ("File locations and shell rules...\n" * 50)
        + "Current time when this message was sent: 2000-01-01 00:00 UTC\n\n"
        + "Test message"
    )
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": raw_preamble}]},
        },
        client,
    )
    for _ in range(20):
        tasks = await router.repository.list_tasks(agent_id="dots", status="pending")
        if tasks:
            break
        await asyncio.sleep(0.05)
    assert len(tasks) == 1
    assert tasks[0].title == "Test message"
    assert tasks[0].instructions == "Test message"

    await router.submit_task(
        task_id=tasks[0].id,
        agent_id="dots",
        result="Test response",
        status="completed",
    )
    await asyncio.gather(*list(gw._inflight_prompts.values()))

    # Normal prompts without OpenMausBot preamble pass through unchanged
    from agentRelay.acp.apps import message_text

    assert message_text("Just a normal prompt") == "Just a normal prompt"


async def test_acp_gateway_reloaded_session_accepts_reused_request_id(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    router = app_instance.state.router
    sessions_file = tmp_path / "acp_reloaded_sessions.json"
    sent1: list[dict[str, Any]] = []

    async def writer1(obj: dict[str, Any]) -> None:
        sent1.append(obj)

    gw1 = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer1,
    )
    await gw1.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": "/tmp"}},
        client,
    )
    sid = sent1[-1]["result"]["sessionId"]

    await gw1.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Turn 1"}]},
        },
        client,
    )
    for _ in range(20):
        tasks = await router.repository.list_tasks(agent_id="dots", status="pending")
        if tasks:
            break
        await asyncio.sleep(0.05)
    assert len(tasks) == 1
    await router.submit_task(
        task_id=tasks[0].id,
        agent_id="dots",
        result="Reply 1",
        status="completed",
    )
    await asyncio.gather(*list(gw1._inflight_prompts.values()))

    # Simulate OpenMausBot respawning agentRelay-acp and reloading the session with id=3 again
    sent2: list[dict[str, Any]] = []

    async def writer2(obj: dict[str, Any]) -> None:
        sent2.append(obj)

    gw2 = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer2,
    )
    await gw2.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "session/load", "params": {"sessionId": sid}},
        client,
    )
    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Turn 2"}]},
        },
        client,
    )
    for _ in range(20):
        tasks2 = await router.repository.list_tasks(agent_id="dots", status="pending")
        if tasks2:
            break
        await asyncio.sleep(0.05)
    assert len(tasks2) == 1
    await router.submit_task(
        task_id=tasks2[0].id,
        agent_id="dots",
        result="Reply 2",
        status="completed",
    )
    await asyncio.gather(*list(gw2._inflight_prompts.values()))

    updates2 = [m for m in sent2 if m.get("method") == "session/update"]
    assert updates2[-1]["params"]["update"]["content"]["text"] == "Reply 2"

    # A second id=3 within the same gw2 process is still deduplicated
    before = len(sent2)
    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Dup"}]},
        },
        client,
    )
    assert len(sent2) == before + 1
    assert sent2[-1]["result"]["stopReason"] == "end_turn"


async def test_fifo_progress_and_monitor(client, app_instance, tmp_path, monkeypatch):
    monkeypatch.setattr("agentRelay.acp.gateway.PROGRESS_DELAY", 0.01)
    sent = []
    started = asyncio.Event()

    async def writer(message):
        sent.append(message)
        if message.get("params", {}).get("update", {}).get("sessionUpdate") == "tool_call":
            started.set()

    gw = ACPGateway("http://testserver", "test-secret-token", write_line=writer,
                    session_store=ACPSessionStore(tmp_path / "queue.json"))
    sid = gw.store.create(target_agent="dots", cwd="").session_id
    bundle = app_instance.state.mcp_bundle
    auth = ("test-ui-user", "test-admin-password")
    assert (await client.get("/ui/partials/exchanges")).status_code == 401
    for idx in (1, 2):
        await gw.handle_message({
            "id": idx, "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": f"question {idx}"},
        }, client)
    worker = gw._inflight_prompts[sid]
    for idx in (1, 2):
        await asyncio.wait_for(started.wait(), 3)
        started.clear()
        items = await bundle.task_list(agent_id="dots")
        assert [item["task"]["title"] for item in items] == [f"question {idx}"]
        panel = await client.get("/ui/partials/exchanges", auth=auth)
        assert "Dots is not subscribed" in panel.text
        assert "Working" in panel.text
        await bundle.task_submit(task_id=items[0]["task"]["id"], agent_id="dots",
                                 result=f"answer {idx}")
    await asyncio.wait_for(worker, 3)
    assert [m["id"] for m in sent if "id" in m] == [1, 2]
    updates = [m["params"]["update"] for m in sent if "params" in m]
    assert [u["content"]["text"] for u in updates if "content" in u] == ["answer 1", "answer 2"]
    assert [u["status"] for u in updates if "status" in u] == ["in_progress", "completed"] * 2
    assert "last 2 answered" in (await client.get("/ui", auth=auth)).text


async def test_steer_after_read(client, app_instance, tmp_path):
    sent = []
    ready = asyncio.Event()

    async def writer(message):
        sent.append(message)
        if message.get("params", {}).get("update", {}).get("availableCommands"):
            ready.set()

    gw = ACPGateway("http://testserver", "test-secret-token", write_line=writer,
                    session_store=ACPSessionStore(tmp_path / "steer.json"))
    sid = gw.store.create(target_agent="dots", cwd="").session_id
    bundle = app_instance.state.mcp_bundle

    async def prompt(idx, text):
        await gw.handle_message({"id": idx, "method": "session/prompt",
                                 "params": {"sessionId": sid, "prompt": text}}, client)

    await prompt(1, "10 + 2")
    await asyncio.wait_for(ready.wait(), 3)
    worker = gw._inflight_prompts[sid]
    task = (await bundle.task_list(agent_id="dots"))[0]["task"]
    key = task["id"]
    denied = await client.post(f"/api/tasks/{key}/steer", json={"text": "wrong"},
                               headers={"Authorization": "Bearer dots-only-token"})
    assert denied.status_code == 403
    await prompt(2, "/steer replace 2 with 5")
    assert "Steer queued" in sent[-2]["params"]["update"]["content"]["text"]
    assert sent[-1]["id"] == 2
    revision = await bundle.task_submit(task_id=key, agent_id="dots", result="12")
    assert revision["status"] == "revision_required" and not revision["saved"]
    assert revision["updated_instructions"].endswith("replace 2 with 5")
    items = await bundle.task_list(agent_id="dots")
    assert len(items) == 1 and items[0]["task"]["id"] == key
    assert items[0]["task"]["instructions"].endswith("replace 2 with 5")
    await bundle.task_submit(task_id=key, agent_id="dots", result="15")
    await asyncio.wait_for(worker, 3)
    assert sent[-2]["params"]["update"]["content"]["text"] == "15"
    assert sent[-1]["id"] == 1


async def test_stopping_gemini_warns_in_the_chat(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.gemini_bridge import GeminiDirect
    from agentRelay.core.agents import GEMINI_NOT_STOPPED

    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    router.bridges["gemini"].direct = direct
    started, release = threading.Event(), threading.Event()
    direct._deliver = lambda prompt: started.set() or release.wait(5) or "late"
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver", token="test-secret-token", default_target="gemini",
        timeout_sec=30, session_store=ACPSessionStore(tmp_path / "acp.json"), write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]
    await gw.handle_message({"id": 2, "method": "session/prompt", "params": {
        "sessionId": sid, "prompt": [{"type": "text", "text": "Long work"}]}}, client)
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await gw.handle_message(
            {"method": "session/cancel", "params": {"sessionId": sid}}, client)
        await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)
    finally:
        release.set()
    # The warning must come before the turn ends, or the chat app drops it.
    assert sent[-2]["params"]["update"]["content"]["text"] == GEMINI_NOT_STOPPED
    assert sent[-1]["result"]["stopReason"] == "cancelled"
    task = (await router.repository.list_tasks(agent_id="gemini"))[0]
    page = await client.get(f"/ui/partials/exchange/{task.id}", auth=(
        "test-ui-user", "test-admin-password"))
    assert page.status_code == 200 and "Gemini phone app" in page.text


async def test_gemini_acp_sessions_use_isolated_thread_keys(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.gemini_bridge import GeminiDirect

    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    router.bridges["gemini"].direct = direct
    seen_threads: list[tuple[str, str | None]] = []

    def fake_deliver(prompt: str, thread_key: str | None = None) -> str:
        seen_threads.append((prompt, thread_key))
        return f"Reply for {thread_key}"

    direct._deliver = fake_deliver
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver", token="test-secret-token", default_target="gemini",
        timeout_sec=30, session_store=ACPSessionStore(tmp_path / "acp.json"), write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid1 = sent[-1]["result"]["sessionId"]
    await gw.handle_message({"id": 2, "method": "session/new", "params": {}}, client)
    sid2 = sent[-1]["result"]["sessionId"]

    for req_id, sid, text in ((3, sid1, "Hello A"), (4, sid2, "Hello B"), (5, sid1, "Again A")):
        await gw.handle_message({"id": req_id, "method": "session/prompt", "params": {
            "sessionId": sid, "prompt": [{"type": "text", "text": text}]}}, client)
        await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)

    assert seen_threads == [
        ("Hello A", f"acp:{sid1}"),
        ("Hello B", f"acp:{sid2}"),
        ("Again A", f"acp:{sid1}"),
    ]


async def test_gemini_new_command_resets_thread_and_persists_generation(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.gemini_bridge import GeminiDirect

    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    router.bridges["gemini"].direct = direct
    seen_threads: list[tuple[str, str | None]] = []

    def fake_deliver(prompt: str, thread_key: str | None = None) -> str:
        seen_threads.append((prompt, thread_key))
        return "OK"

    direct._deliver = fake_deliver
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    sessions_path = tmp_path / "acp.json"
    gw = ACPGateway(
        base_url="http://testserver", token="test-secret-token", default_target="gemini",
        timeout_sec=30, session_store=ACPSessionStore(sessions_path), write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]

    # First turn uses initial thread key
    await gw.handle_message({"id": 2, "method": "session/prompt", "params": {
        "sessionId": sid, "prompt": [{"type": "text", "text": "First"}]}}, client)
    await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)

    # /new alone resets thread generation and clears history
    await gw.handle_message({"id": 3, "method": "session/prompt", "params": {
        "sessionId": sid, "prompt": [{"type": "text", "text": "/new"}]}}, client)
    assert "Started a new Gemini conversation" in sent[-2]["params"]["update"]["content"]["text"]
    assert sent[-1]["result"]["stopReason"] == "end_turn"
    reloaded = ACPSessionStore(sessions_path).get(sid)
    assert reloaded is not None and reloaded.thread_generation == 1 and reloaded.history == []

    # /new <prompt> resets again and immediately sends on :g2
    await gw.handle_message({"id": 4, "method": "session/prompt", "params": {
        "sessionId": sid, "prompt": [{"type": "text", "text": "/new Fresh start"}]}}, client)
    await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)

    assert seen_threads == [
        ("First", f"acp:{sid}"),
        ("Fresh start", f"acp:{sid}:g2"),
    ]


async def test_gemini_new_command_waits_when_turn_in_flight(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.gemini_bridge import GeminiDirect

    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    router.bridges["gemini"].direct = direct
    started, release = threading.Event(), threading.Event()

    def slow_deliver(prompt: str, thread_key: str | None = None) -> str:
        started.set()
        release.wait(5)
        return "done"

    direct._deliver = slow_deliver
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver", token="test-secret-token", default_target="gemini",
        timeout_sec=30, session_store=ACPSessionStore(tmp_path / "acp.json"), write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]
    await gw.handle_message({"id": 2, "method": "session/prompt", "params": {
        "sessionId": sid, "prompt": [{"type": "text", "text": "Working"}]}}, client)
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await gw.handle_message({"id": 3, "method": "session/prompt", "params": {
            "sessionId": sid, "prompt": [{"type": "text", "text": "/new"}]}}, client)
        assert "Wait for the current Gemini turn" in sent[-2]["params"]["update"]["content"]["text"]
        assert gw.store.get(sid).thread_generation == 0
    finally:
        release.set()
        await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)


async def test_non_admin_cannot_set_thread_key(client: httpx.AsyncClient, app_instance) -> None:
    resp = await client.post(
        "/api/tasks",
        headers={"Authorization": "Bearer dots-only-token"},
        json={
            "from_agent": "dots",
            "to_agent": "gemini",
            "title": "Spoof",
            "instructions": "Hello",
            "thread_key": "acp:victim-session",
            "wake_target": False,
        },
    )
    assert resp.status_code == 201
    task_id = resp.json()["task"]["id"]
    task = await app_instance.state.router.repository.get_task(task_id)
    assert task is not None and task.thread_key is None


async def test_acp_gemini_thought_level_option_and_persistence(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    sent: list[dict[str, Any]] = []
    sessions_file = tmp_path / "acp_sessions.json"

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    # Non-gemini target does NOT expose thought_level
    gw_dots = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer,
    )
    await gw_dots.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {}}, client
    )
    dots_opts = sent[-1]["result"]["configOptions"]
    assert all(opt.get("id") != "thought_level" for opt in dots_opts)

    # Gemini target (even when locked=True) exposes thought_level and allows updating it
    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="gemini",
        only_target=True,
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer,
    )
    await gw.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {}}, client
    )
    sid = sent[-1]["result"]["sessionId"]
    opts = sent[-1]["result"]["configOptions"]
    thought_opt = next(opt for opt in opts if opt["id"] == "thought_level")
    assert thought_opt["category"] == "thought_level"
    assert thought_opt["currentValue"] == "default"
    assert [o["value"] for o in thought_opt["options"]] == [
        "default",
        "neon",
        "carbon",
        "carbon-high",
    ]

    # Reject unknown reasoning effort
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/set_config_option",
            "params": {"sessionId": sid, "configId": "thought_level", "value": "invalid"},
        },
        client,
    )
    assert sent[-1]["error"]["code"] == -32602

    # Valid update succeeds even with only_target=True
    await gw.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "session/set_config_option",
            "params": {"sessionId": sid, "configId": "thought_level", "value": "carbon-high"},
        },
        client,
    )
    updated_opts = sent[-1]["result"]["configOptions"]
    thought_opt = next(opt for opt in updated_opts if opt["id"] == "thought_level")
    assert thought_opt["currentValue"] == "carbon-high"
    assert gw.store.get(sid).reasoning_effort == "carbon-high"  # type: ignore[union-attr]

    # Persists across gateway reload
    gw2 = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="gemini",
        only_target=True,
        timeout_sec=10.0,
        session_store=ACPSessionStore(sessions_file),
        write_line=writer,
    )
    await gw2.handle_message(
        {"jsonrpc": "2.0", "id": 5, "method": "session/load", "params": {"sessionId": sid}},
        client,
    )
    reloaded_opts = sent[-1]["result"]["configOptions"]
    thought_opt = next(o for o in reloaded_opts if o["id"] == "thought_level")
    assert thought_opt["currentValue"] == "carbon-high"

    # Prompt sends reasoning_effort to /api/tasks when non-default
    router = app_instance.state.router
    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Use carbon"}]},
        },
        client,
    )
    for _ in range(20):
        tasks = await router.repository.list_tasks(agent_id="gemini", status="pending")
        if tasks:
            break
        await asyncio.sleep(0.05)
    assert len(tasks) == 1
    assert "effort:carbon-high" in tasks[0].context_refs
    await router.submit_task(task_id=tasks[0].id, agent_id="gemini", result="Done")
    await asyncio.gather(*list(gw2._inflight_prompts.values()))

    # Switching back to default omits effort:* from context_refs
    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "session/set_config_option",
            "params": {"sessionId": sid, "configId": "thought_level", "value": "default"},
        },
        client,
    )
    await gw2.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Normal turn"}]},
        },
        client,
    )
    for _ in range(20):
        tasks = await router.repository.list_tasks(agent_id="gemini", status="pending")
        if tasks:
            break
        await asyncio.sleep(0.05)
    assert len(tasks) == 1
    assert not any(r.startswith("effort:") for r in tasks[0].context_refs)
    await router.submit_task(task_id=tasks[0].id, agent_id="gemini", result="Done")
    await asyncio.gather(*list(gw2._inflight_prompts.values()))

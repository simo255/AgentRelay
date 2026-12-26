"""Replies after a chat timeout, errors shown to agents and cleanup of chat history."""

import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from agentRelay.acp import ACPGateway, ACPSessionStore

ADMIN = {"Authorization": "Bearer test-secret-token"}


async def _closed_chat(client, app, query: str):
    router = app.state.router
    notify = app.state.bridges["mausbot"].notify_task_completed = AsyncMock()
    task, _ = await router.assign_task(
        "mausbot", "muse", "t", "i", wake_target=False, notify_origin=False
    )
    response = await client.post(f"/api/tasks/{task.id}/cancel{query}", headers=ADMIN)
    assert response.json()["status"] == "failed"
    return router, task.id, notify


@pytest.mark.parametrize("status", ["completed", "failed"])
async def test_reply_after_timeout_is_saved_and_delivered_once(client, app_instance, status):
    router, task_id, notify = await _closed_chat(client, app_instance, "?reason=timeout")
    page = await client.get(
        f"/ui/partials/exchange/{task_id}", auth=("test-ui-user", "test-admin-password")
    )
    assert "No reply before the time limit" in page.text

    updated = await router.submit_task(task_id, "muse", "late answer", status=status)
    assert (updated.status, updated.result) == (status, "late answer")
    assert not updated.error_message
    notify.assert_awaited_once()
    with pytest.raises(ValueError, match="already finalized"):
        await router.submit_task(task_id, "muse", "again")
    notify.assert_awaited_once()


async def test_reply_after_user_stop_is_refused(client, app_instance):
    router, task_id, notify = await _closed_chat(client, app_instance, "")
    with pytest.raises(ValueError, match="already finalized"):
        await router.submit_task(task_id, "muse", "late answer")
    notify.assert_not_awaited()


async def test_gateway_reports_a_timeout(tmp_path):
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        gateway = ACPGateway("http://relay", "t", timeout_sec=0)
        gateway._write_line_cb = AsyncMock()
        gateway._create_relay_task = AsyncMock(return_value="t1")
        session = gateway.store.create("muse")
        await gateway._run_prompt_turn(1, session, "hi", http)
    assert [str(url) for url in seen] == ["http://relay/api/tasks/t1/cancel?reason=timeout"]


@pytest.mark.parametrize("tool, args, message", [
    ("task_submit", {"task_id": "nope", "agent_id": "dots", "result": "x"}, "not found"),
    ("task_list", {"agent_id": "muse"}, "cannot act as"),
    ("task_assign", {"from_agent": "dots", "to_agent": "bob", "title": "t", "instructions": "i"},
     "Unknown agent_id"),
])
async def test_agents_can_read_errors(client, tool, args, message):
    headers = {"Authorization": "Bearer dots-only-token",
               "Accept": "application/json, text/event-stream"}

    async def rpc(method: str, params: dict) -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return await client.post("/mcp", headers=headers, json=body)

    opened = await rpc("initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    })
    assert "mcp-session-id" not in opened.headers  # Nothing to lose when the relay restarts.
    result = (await rpc("tools/call", {"name": tool, "arguments": args})).json()["result"]
    assert result["isError"] is True
    assert message in result["content"][0]["text"]


def test_old_chat_history_is_forgotten(tmp_path):
    day = 86400
    turn = [{"role": "user", "text": "secret"}]
    rows = [
        {"session_id": name, "target_agent": "muse", "history": turn, **extra}
        for name, extra in (
            ("old", {"updated_at": time.time() - 91 * day}),
            ("old_closed", {"updated_at": time.time() - 91 * day, "closed": True}),
            ("recent", {"updated_at": time.time() - 89 * day}),
            ("legacy", {}),
        )
    ]

    def saved(days: int) -> tuple[ACPSessionStore, dict]:
        sub = tmp_path / f"days_{days}"
        sub.mkdir()
        path = sub / "sessions.json"
        path.write_text(json.dumps({"sessions": rows}), encoding="utf-8")
        store = ACPSessionStore(path, days)
        store.save()
        data = [
            json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(store.sessions_dir.glob("*.json"))
        ]
        by_id = {row["session_id"]: row for row in data}
        assert store.get("old").history == by_id["old"]["history"]
        return store, by_id

    store90, kept = saved(90)
    assert kept["old"]["history"] == []
    assert "old_closed" not in kept and store90.get("old_closed") is None
    assert kept["recent"]["history"] == kept["legacy"]["history"] == turn
    assert kept["legacy"]["updated_at"] > time.time() - 60

    store0, kept0 = saved(0)
    assert kept0["old"]["history"] == turn
    assert kept0["old_closed"]["history"] == turn and store0.get("old_closed") is not None

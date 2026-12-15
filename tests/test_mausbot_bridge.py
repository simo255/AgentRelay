"""Tests for OpenMausBot bridge."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx

from agentRelay.bridges.mausbot_bridge import MausBotBridge
from agentRelay.core.schemas import TaskRead


def _sample_task() -> TaskRead:
    now = datetime.now(UTC)
    return TaskRead(
        id="33333333-3333-3333-3333-333333333333",
        from_agent="dots",
        to_agent="mausbot",
        title="Run local backup",
        instructions="Snapshot data directory",
        status="queued",
        created_at=now,
        updated_at=now,
    )


async def test_mausbot_bridge_webhook_and_completion_callback(monkeypatch) -> None:
    mock_post = AsyncMock(
        return_value=httpx.Response(
            200,
            json={"ok": True},
            request=httpx.Request("POST", "http://mausbot.local:8080/webhook"),
        )
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    bridge = MausBotBridge(
        webhook_url="http://mausbot.local:8080/webhook",
        webhook_secret="mausbot-secret",
    )
    result = await bridge.wake(_sample_task())
    assert result.delivered is True
    assert result.delivery_method == "mausbot_webhook"

    completed_task = _sample_task().model_copy(update={"status": "completed", "result": "Done"})
    await bridge.notify_task_completed(completed_task)
    assert mock_post.await_count == 2


async def test_removed_endpoints_are_gone(client: httpx.AsyncClient) -> None:
    headers = {"Authorization": "Bearer test-secret-token", "X-MausBot-Secret": "mausbot-secret"}
    for path in ("/api/webhooks/mausbot", "/api/memory", "/api/memory/sync", "/ui/memory"):
        assert (await client.post(path, headers=headers, json={})).status_code == 404


async def test_webhook_secret_never_reaches_logs_or_results(monkeypatch, caplog) -> None:
    caplog.set_level("INFO")
    status = [202]
    transport = httpx.MockTransport(lambda request: httpx.Response(status[0]))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))
    bridge = MausBotBridge(webhook_url="http://127.0.0.1:8800/hooks/wh_1/example-secret")
    details = [(await bridge.wake(_sample_task())).detail]
    status[0] = 500
    details.append((await bridge.wake(_sample_task())).detail)
    await bridge.notify_task_completed(_sample_task())
    assert "/hooks/***" in caplog.text and "202" in caplog.text
    assert "example-secret" not in caplog.text + str(details)

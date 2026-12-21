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


async def test_openbot_bridge_delivers_tasks_and_completions(monkeypatch) -> None:
    import json

    from agentRelay.bridges.openbot_alerts import OpenBotAlerts

    seen: list[tuple[str, dict, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), dict(request.headers), json.loads(request.content)))
        return httpx.Response(200, json={"ok": True})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    bridge = OpenBotAlerts("https://signal.openbot.run/hooks/test", "whsec_dGVzdHNlY3JldA==")

    assert bridge.retry_wake is True
    assert await bridge.healthcheck() is True

    task = _sample_task()
    result = await bridge.wake(task)
    assert result.delivered is True
    assert result.status == "completed"
    assert result.delivery_method == "openbot_webhook"
    assert result.detail == "Delivered to OpenBot"

    completed = task.model_copy(update={"status": "completed", "result": "All done"})
    await bridge.notify_task_completed(completed)

    assert len(seen) == 2
    url0, headers0, body0 = seen[0]
    assert url0 == "https://signal.openbot.run/hooks/test"
    assert headers0.get("webhook-id", "").startswith("msg_")
    assert headers0.get("webhook-timestamp")
    assert headers0.get("webhook-signature", "").startswith("v1,")
    assert body0["type"] == "task.assigned"
    assert body0["event"] == "task.assigned"
    assert body0["task_id"] == task.id
    assert body0["from_agent"] == "dots"
    assert "Snapshot data directory" in body0["message"]

    _, _, body1 = seen[1]
    assert body1["type"] == "task.completed"
    assert body1["event"] == "task.completed"
    assert "All done" in body1["message"]


def test_main_selects_configured_home_app_bridge(tmp_path) -> None:
    from agentRelay.bridges.openbot_alerts import OpenBotAlerts
    from agentRelay.config import Settings
    from agentRelay.main import create_app

    base = {
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'relay.db'}",
        "oauth_state_path": str(tmp_path / "oauth.json"),
        "mcp_subscriptions_path": str(tmp_path / "subs.json"),
        "files_path": str(tmp_path / "files"),
    }
    openbot_app = create_app(Settings(
        **base,
        openbot_webhook_url="https://signal.openbot.run/hooks/test",
        openbot_webhook_secret="whsec_dGVzdHNlY3JldA==",
    ))
    assert isinstance(openbot_app.state.bridges["mausbot"], OpenBotAlerts)

    mausbot_app = create_app(Settings(
        **base,
        mausbot_webhook_url="http://127.0.0.1:8800/hooks/test",
        openbot_webhook_url="https://signal.openbot.run/hooks/test",
        openbot_webhook_secret="whsec_dGVzdHNlY3JldA==",
    ))
    assert isinstance(mausbot_app.state.bridges["mausbot"], MausBotBridge)


async def test_router_completes_one_way_openbot_delivery(app_instance, monkeypatch) -> None:
    from agentRelay.bridges.openbot_alerts import OpenBotAlerts

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={"ok": True}))
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))

    router = app_instance.state.router
    router.register_bridge(
        OpenBotAlerts("https://signal.openbot.run/hooks/test", "whsec_dGVzdHNlY3JldA==")
    )
    task, dispatch = await router.assign_task(
        from_agent="grok",
        to_agent="mausbot",
        title="Summary",
        instructions="Here is the note",
        wake_target=True,
    )
    assert dispatch is not None and dispatch.status == "completed"
    assert task.status == "completed"
    assert task.result == "Delivered to OpenBot"

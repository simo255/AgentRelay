"""Tests for OpenAI Dots bridge (MCP Events + polling fallback)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import httpx

from agentRelay.bridges.dots_bridge import DotsBridge
from agentRelay.core.schemas import TaskRead
from agentRelay.mcp_server.events import MCPEventManager


def _sample_task() -> TaskRead:
    now = datetime.now(UTC)
    return TaskRead(
        id="11111111-1111-1111-1111-111111111111",
        from_agent="mausbot",
        to_agent="dots",
        title="Analyze telemetry",
        instructions="Check latency spikes",
        status="queued",
        created_at=now,
        updated_at=now,
    )


async def test_dots_bridge_push_with_active_subscriber() -> None:
    event_mgr = MCPEventManager()
    bridge = DotsBridge(event_manager=event_mgr, mcp_events_enabled=True)
    task = _sample_task()

    async with event_mgr.subscribe() as queue:
        result = await bridge.wake(task)
        assert result.delivered is True
        assert result.status == "dispatched"
        assert result.delivery_method == "mcp_event"
        pushed = queue.get_nowait()
        assert pushed["task_id"] == task.id
        assert pushed["title"] == "Analyze telemetry"


async def test_dots_bridge_push_via_webhook(monkeypatch) -> None:
    mock_post = AsyncMock(
        return_value=httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", "https://dots.local/events"))
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    event_mgr = MCPEventManager(event_webhook_url="https://dots.local/events")
    bridge = DotsBridge(event_manager=event_mgr, mcp_events_enabled=True)
    result = await bridge.wake(_sample_task())

    assert result.delivered is True
    assert result.delivery_method == "mcp_event"
    mock_post.assert_awaited_once()


async def test_dots_bridge_fallback_when_no_session() -> None:
    event_mgr = MCPEventManager()
    bridge = DotsBridge(event_manager=event_mgr, mcp_events_enabled=True)
    result = await bridge.wake(_sample_task())

    assert result.delivered is False
    assert result.status == "queued"
    assert result.delivery_method == "mcp_poll_fallback"
    assert await bridge.healthcheck() is True
    assert isinstance(MagicMock(), MagicMock)


async def test_mcp_events_subscribe_verify_deliver_and_unsubscribe(
    client: httpx.AsyncClient, app_instance, test_settings, monkeypatch
) -> None:
    import base64
    import json
    import socket

    from agentRelay.mcp_server.events import MCPEventManager, sign_standard_webhook

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))
        ],
    )

    headers = {
        "Authorization": "Bearer test-secret-token",
        "Accept": "application/json, text/event-stream",
    }

    # 1. events/list advertises task.assigned
    listed = await client.post(
        "/mcp",
        headers=headers,
        json={"jsonrpc": "2.0", "id": 10, "method": "events/list"},
    )
    assert listed.status_code == 200
    events = listed.json()["result"]["events"]
    assert len(events) == 1
    assert events[0]["name"] == "task.assigned"
    assert events[0]["delivery"] == ["webhook"]
    assert "to_agent" in events[0]["inputSchema"]["properties"]

    # Mock outbound webhook POST for verification challenge and event delivery
    captured_posts: list[dict] = []
    secret_b64 = base64.b64encode(b"super-secret-32-byte-signing-key").decode("ascii")
    secret = f"whsec_{secret_b64}"

    orig_post = httpx.AsyncClient.post

    async def fake_post(self, url, **kwargs):
        if str(url).startswith("/"):
            return await orig_post(self, url, **kwargs)
        raw_body = kwargs.get("content") or ""
        req_headers = kwargs.get("headers") or {}
        captured_posts.append({"url": url, "body": raw_body, "headers": req_headers})
        parsed = json.loads(raw_body)
        if parsed.get("type") == "verification":
            return httpx.Response(
                200,
                json={"challenge": parsed["challenge"]},
                request=httpx.Request("POST", url),
            )
        return httpx.Response(200, json={"ok": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    # 2. events/subscribe verifies callback and persists subscription
    sub_resp = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 11,
            "method": "events/subscribe",
            "params": {
                "name": "task.assigned",
                "arguments": {"to_agent": "chatgpt"},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://chatgpt.com/connector/events/cb_1",
                    "secret": secret,
                },
                "cursor": None,
            },
        },
    )
    assert sub_resp.status_code == 200
    sub_result = sub_resp.json()["result"]
    sub_id = sub_result["id"]
    assert sub_result["subscriptionId"] == sub_id
    assert sub_result["cursor"] is None
    assert sub_result["truncated"] is False
    assert sub_result["resultType"] == "complete"
    assert len(captured_posts) == 1

    # Persisted on disk across reload
    reloaded = MCPEventManager(subscriptions_path=test_settings.mcp_subscriptions_path)
    assert sub_id in reloaded.subscriptions
    assert reloaded.subscriptions[sub_id].to_agent == "dots"

    # 3. Assigning task to dots delivers Standard Webhooks signed payload
    router = app_instance.state.router
    task, dispatch = await router.assign_task(
        from_agent="mausbot",
        to_agent="dots",
        title="Check prod",
        instructions="Inspect logs",
        wake_target=True,
    )
    assert dispatch is not None
    assert dispatch.delivered is True
    assert dispatch.delivery_method == "mcp_event"
    assert len(captured_posts) == 2

    delivery = captured_posts[1]
    hdrs = delivery["headers"]
    assert hdrs["X-MCP-Subscription-Id"] == sub_id
    expected_sig = sign_standard_webhook(
        secret, hdrs["webhook-id"], hdrs["webhook-timestamp"], delivery["body"]
    )
    assert hdrs["webhook-signature"] == expected_sig
    delivered_json = json.loads(delivery["body"])
    assert delivered_json["name"] == "task.assigned"
    assert delivered_json["data"]["task_id"] == task.id

    # 4. events/unsubscribe removes subscription
    unsub_resp = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 12,
            "method": "events/unsubscribe",
            "params": {"subscriptionId": sub_id},
        },
    )
    assert unsub_resp.status_code == 200
    assert unsub_resp.json()["result"]["unsubscribed"] is True


async def test_mcp_event_auto_prunes_404_subscription(tmp_path, monkeypatch) -> None:
    import base64
    import socket

    from agentRelay.mcp_server.events import MCPEventSubscription

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))
        ],
    )

    test_secret = f"whsec_{base64.b64encode(b'test-signing-key').decode('ascii')}"
    subs_file = tmp_path / "mcp_subscriptions.json"
    event_mgr = MCPEventManager(subscriptions_path=str(subs_file))
    event_mgr.subscriptions["sub_dead"] = MCPEventSubscription(
        subscription_id="sub_dead",
        event_name="task.assigned",
        to_agent="dots",
        url="https://connectors.api.openai.com/webhook/mcp-events/dead",
        secret=test_secret,
        refresh_before="2099-01-01T00:00:00Z",
    )
    event_mgr.subscriptions["sub_ok"] = MCPEventSubscription(
        subscription_id="sub_ok",
        event_name="task.assigned",
        to_agent="dots",
        url="https://connectors.api.openai.com/webhook/mcp-events/ok",
        secret=test_secret,
        refresh_before="2099-01-01T00:00:00Z",
    )
    event_mgr._save_subscriptions()

    async def fake_post(self, url, **kwargs):
        status = 404 if str(url).endswith("/dead") else 200
        return httpx.Response(
            status,
            json={"ok": status == 200},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    delivered = await event_mgr.emit_task_event(
        agent_id="dots",
        task_id="task-123",
        title="Test message",
        instructions="Test message",
        from_agent="mausbot",
    )
    assert delivered is True
    assert "sub_dead" not in event_mgr.subscriptions
    assert "sub_ok" in event_mgr.subscriptions

    reloaded = MCPEventManager(subscriptions_path=str(subs_file))
    assert "sub_dead" not in reloaded.subscriptions
    assert "sub_ok" in reloaded.subscriptions


async def test_dots_reminders_use_new_signed_events_for_same_task(monkeypatch):
    import base64
    import json
    import socket

    from agentRelay.mcp_server.events import MCPEventSubscription, sign_standard_webhook

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )

    manager = MCPEventManager()
    secret = "whsec_" + base64.b64encode(b"signing-key").decode()
    manager.subscriptions["s"] = MCPEventSubscription(
        subscription_id="s", event_name="task.assigned", to_agent="dots",
        url="https://example.org/hook", secret=secret, refresh_before="2099-01-01T00:00:00Z",
    )
    task = _sample_task()
    ids = []

    async def post(self, url, *, content, headers, extensions=None):
        body = json.loads(content)
        assert body["data"]["task_id"] == task.id
        assert headers["webhook-id"] == body["eventId"]
        assert headers["webhook-signature"] == sign_standard_webhook(
            secret, body["eventId"], headers["webhook-timestamp"], content
        )
        ids.append(body["eventId"])
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    bridge = DotsBridge(manager)
    assert (await bridge.wake(task)).delivered
    assert (await bridge.wake(task)).delivered
    assert await bridge.remind(task)
    assert await bridge.remind(task)
    assert ids[0] == ids[1]
    assert len(set(ids)) == 3

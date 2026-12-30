"""Tests for GrokBridge webhook routine wake-up and inbox fallback."""

import base64
import json

import httpx

from agentRelay.bridges.grok_bridge import GrokBridge
from agentRelay.core.schemas import TaskRead
from agentRelay.db.models import utc_now
from agentRelay.mcp_server.events import sign_standard_webhook


def _sample_task() -> TaskRead:
    now = utc_now()
    return TaskRead(
        id="task-grok-1",
        from_agent="mausbot",
        to_agent="grok",
        title="Check status",
        instructions="Say hello from Grok Bot.",
        status="queued",
        notify_origin=True,
        created_at=now,
        updated_at=now,
    )


async def test_grok_bridge_falls_back_to_inbox_when_unconfigured() -> None:
    bridge = GrokBridge()
    assert not bridge.configured
    assert not bridge.retry_wake
    assert not bridge.can_remind

    result = await bridge.wake(_sample_task())
    assert result.delivered is True
    assert result.status == "queued"
    assert result.delivery_method == "mcp_inbox"
    assert await bridge.remind(_sample_task()) is False
    assert await bridge.healthcheck() is True


async def test_grok_bridge_sends_signed_standard_webhook() -> None:
    captured: list[httpx.Request] = []
    raw_secret = base64.b64encode(b"grok-test-secret-bytes-1234567890").decode("ascii")
    secret = f"whsec_{raw_secret}"

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bridge = GrokBridge("https://grok.example.com/webhooks/routine", secret, client=client)
    assert bridge.configured
    assert bridge.retry_wake
    assert bridge.can_remind

    task = _sample_task()
    result = await bridge.wake(task)
    await client.aclose()

    assert result.delivered is True
    assert result.status == "dispatched"
    assert result.delivery_method == "grok_webhook"
    assert len(captured) == 1

    req = captured[0]
    assert str(req.url) == "https://grok.example.com/webhooks/routine"
    assert req.headers["content-type"] == "application/json"
    webhook_id = req.headers["webhook-id"]
    webhook_ts = req.headers["webhook-timestamp"]
    body_text = req.content.decode("utf-8")
    expected_sig = sign_standard_webhook(secret, webhook_id, webhook_ts, body_text)
    assert req.headers["webhook-signature"] == expected_sig

    payload = json.loads(body_text)
    assert payload["event"] == "task.assigned"
    assert payload["task_id"] == task.id
    assert payload["to_agent"] == "grok"
    assert payload["from_agent"] == "mausbot"


async def test_grok_bridge_reports_retryable_failure_on_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    secret = f"whsec_{base64.b64encode(b'0123456789abcdef0123456789abcdef').decode('ascii')}"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bridge = GrokBridge("https://grok.example.com/webhooks/routine", secret, client=client)

    result = await bridge.wake(_sample_task())
    await client.aclose()

    assert result.delivered is False
    assert result.status == "queued"
    assert result.delivery_method == "grok_webhook_fallback"
    assert result.uncertain is False


async def test_grok_bridge_reminder_uses_reminder_event() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200)

    secret = f"whsec_{base64.b64encode(b'abcdef0123456789abcdef0123456789').decode('ascii')}"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bridge = GrokBridge("https://grok.example.com/webhooks/routine", secret, client=client)

    assert await bridge.remind(_sample_task()) is True
    await client.aclose()

    assert len(seen) == 1
    assert seen[0]["event"] == "task.reminder"
    assert seen[0]["task_id"] == "task-grok-1"


async def test_grok_bridge_uses_bearer_auth_for_non_whsec_secret() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"success": True, "runUuid": "run-123"})

    secret = "grok-bot-bearer-key-1234567890"
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    bridge = GrokBridge("https://api2.cursor.sh/webhooks/routine", secret, client=client)

    result = await bridge.wake(_sample_task())
    await client.aclose()

    assert result.delivered is True
    assert result.status == "dispatched"
    assert result.delivery_method == "grok_webhook"
    assert len(captured) == 1
    req = captured[0]
    assert req.headers["authorization"] == f"Bearer {secret}"
    assert "webhook-signature" not in req.headers

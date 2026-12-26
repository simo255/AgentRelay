"""Tests for pooled HTTP clients, lifecycle shutdown, and concurrent MCP webhook fan-out."""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx

from agentRelay.bridges.mausbot_bridge import MausBotBridge
from agentRelay.bridges.muse_bridge import MuseBridge
from agentRelay.bridges.openbot_alerts import OpenBotAlerts
from agentRelay.config import Settings
from agentRelay.core.schemas import TaskRead
from agentRelay.main import create_app
from agentRelay.mcp_server.events import (
    MCPEventManager,
    MCPEventSubscription,
    sign_standard_webhook,
)


def _sample_task(to_agent: str = "mausbot", from_agent: str = "dots") -> TaskRead:
    now = datetime.now(UTC)
    return TaskRead(
        id="44444444-4444-4444-4444-444444444444",
        from_agent=from_agent,
        to_agent=to_agent,
        title="Benchmark task",
        instructions="Verify pooled HTTP clients and concurrent delivery",
        status="queued",
        created_at=now,
        updated_at=now,
    )


def _test_secret(label: str = "signing-key") -> str:
    return "whsec_" + base64.b64encode(label.encode("utf-8")).decode("ascii")


@asynccontextmanager
async def _local_keepalive_server(delay_sec: float = 0.0):
    """Minimal HTTP/1.1 keep-alive server that counts accepted TCP connections and requests."""
    state: dict[str, object] = {
        "connections": 0,
        "requests": [],
        "delay_sec": delay_sec,
    }

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        state["connections"] = int(state["connections"]) + 1
        try:
            while True:
                request_line = await reader.readline()
                if not request_line:
                    break
                parts = request_line.decode("latin-1").strip().split(" ")
                path = parts[1] if len(parts) > 1 else "/"
                headers: dict[str, str] = {}
                while True:
                    hdr = await reader.readline()
                    if hdr in (b"\r\n", b"\n", b""):
                        break
                    name, _, val = hdr.decode("latin-1").partition(":")
                    headers[name.strip().lower()] = val.strip()
                content_length = int(headers.get("content-length", "0"))
                body = await reader.readexactly(content_length) if content_length else b""
                state["requests"].append({"path": path, "headers": headers, "body": body})
                current_delay = float(state["delay_sec"])
                if current_delay > 0:
                    await asyncio.sleep(current_delay)
                resp_body = b'{"ok":true}'
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    b"Connection: keep-alive\r\n"
                    + f"Content-Length: {len(resp_body)}\r\n\r\n".encode("ascii")
                    + resp_body
                )
                writer.write(resp)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield f"http://127.0.0.1:{port}", state


async def test_mausbot_bridge_reuses_single_client_and_closes(monkeypatch) -> None:
    created: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True}))

    def tracking_client(**kwargs):
        client = real_client(transport=transport, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("agentRelay.bridges.mausbot_bridge.httpx.AsyncClient", tracking_client)

    bridge = MausBotBridge(
        webhook_url="http://mausbot.local/hooks/id/secret",
        webhook_secret="sec",
        mcp_url="http://mausbot.local/mcp",
    )
    assert created == []  # Lazily initialized on first request.

    task = _sample_task()
    assert (await bridge.wake(task)).delivered is True
    await bridge.notify_task_completed(task)
    assert await bridge.send_alert("disk warning") is True
    assert await bridge._call_mausbot_mcp(task) is True
    assert len(created) == 1
    assert not created[0].is_closed

    await bridge.close()
    assert created[0].is_closed


async def test_openbot_alerts_reuses_single_client_and_closes(monkeypatch) -> None:
    created: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True}))

    def tracking_client(**kwargs):
        client = real_client(transport=transport, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("agentRelay.bridges.openbot_alerts.httpx.AsyncClient", tracking_client)

    bridge = OpenBotAlerts("https://signal.openbot.run/hooks/test", _test_secret())
    assert created == []

    task = _sample_task()
    assert (await bridge.wake(task)).delivered is True
    await bridge.notify_task_completed(task)
    assert await bridge.send_alert("alert text") is True
    assert len(created) == 1
    assert not created[0].is_closed

    await bridge.close()
    assert created[0].is_closed


async def test_muse_bridge_reuses_single_client_and_closes(monkeypatch, tmp_path) -> None:
    created: list[httpx.AsyncClient] = []
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _req: httpx.Response(200))

    def tracking_client(**kwargs):
        client = real_client(transport=transport, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr("agentRelay.bridges.muse_bridge.httpx.AsyncClient", tracking_client)

    session_file = tmp_path / "muse_session.txt"
    session_file.write_text("vm_id=vm-1\ncookie=session=abc\n", encoding="utf-8")
    bridge = MuseBridge(session_path=str(session_file))
    assert created == []

    task = _sample_task(to_agent="muse", from_agent="mausbot").model_copy(
        update={"notify_origin": False}
    )
    first = await bridge.wake(task)
    assert first.delivered is True
    assert first.delivery_method == "muse_wake"
    bridge.woken_at = None
    second = await bridge.wake(task)
    assert second.delivered is True
    assert second.delivery_method == "muse_wake"
    assert len(created) == 1
    assert not created[0].is_closed

    await bridge.close()
    assert created[0].is_closed


async def test_mcp_event_manager_reuses_clients_and_disables_redirects(monkeypatch) -> None:
    created: list[tuple[dict, httpx.AsyncClient]] = []
    real_client = httpx.AsyncClient
    redirect_followed = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal redirect_followed
        if str(request.url) == "https://evil.example/redirected":
            redirect_followed = True
            return httpx.Response(200)
        if str(request.url).endswith("/redirect"):
            return httpx.Response(302, headers={"Location": "https://evil.example/redirected"})
        body = json.loads(request.content or b"{}")
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)

    def tracking_client(**kwargs):
        client = real_client(transport=transport, **kwargs)
        created.append((kwargs, client))
        return client

    monkeypatch.setattr("agentRelay.mcp_server.events.httpx.AsyncClient", tracking_client)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))
        ],
    )

    mgr = MCPEventManager(event_webhook_url="https://93.184.216.34/static")
    assert created == []

    secret = _test_secret()
    await mgr.subscribe_webhook(
        "task.assigned", {"to_agent": "dots"}, "https://93.184.216.34/sub1", secret
    )
    mgr.subscriptions["sub_redirect"] = MCPEventSubscription(
        subscription_id="sub_redirect",
        event_name="task.assigned",
        to_agent="dots",
        url="https://93.184.216.34/redirect",
        secret=secret,
        refresh_before="2099-01-01T00:00:00Z",
    )

    assert await mgr.emit_task_event("dots", "task-1", "T1", "I1") is True
    assert await mgr.emit_task_event("dots", "task-2", "T2", "I2") is True

    # Exactly two pooled clients: one for subscriptions (follow_redirects=False), one for static.
    assert len(created) == 2
    sub_kwargs = [kw for kw, _ in created if kw.get("follow_redirects") is False]
    assert len(sub_kwargs) == 1
    assert sub_kwargs[0]["timeout"] == 10.0
    assert redirect_followed is False

    await mgr.close()
    assert all(client.is_closed for _, client in created)


async def test_lifespan_shutdown_closes_all_pooled_http_clients(tmp_path) -> None:
    db_file = tmp_path / "lifespan.db"
    settings = Settings(
        hub_base_url="http://testserver",
        hub_api_token="test-secret-token",
        hub_oauth_admin_password="test-admin-password",
        ui_username="test-ui-user",
        oauth_state_path=str(tmp_path / "oauth_state.json"),
        files_path=str(tmp_path / "files"),
        database_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
        mcp_subscriptions_path=str(tmp_path / "mcp_subscriptions.json"),
    )
    app = create_app(settings)
    clients: list[httpx.AsyncClient] = []

    async with app.router.lifespan_context(app):
        mcp_mgr: MCPEventManager = app.state.mcp_event_manager
        mausbot: MausBotBridge = app.state.alert_channels["mausbot"]
        openbot: OpenBotAlerts = app.state.alert_channels["openbot"]
        muse: MuseBridge = app.state.bridges["muse"]

        clients.extend(
            [
                mcp_mgr._get_webhook_client(),
                mcp_mgr._get_subscription_client(),
                mausbot._get_client(),
                openbot._get_client(),
                muse._get_client(),
            ]
        )
        assert all(not c.is_closed for c in clients)

    assert all(c.is_closed for c in clients)


async def test_emit_task_event_concurrent_bounded_by_semaphore() -> None:
    in_flight = 0
    max_in_flight = 0
    received: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        try:
            await asyncio.sleep(0.05)
            received.append(str(request.url))
            return httpx.Response(200, json={"ok": True})
        finally:
            in_flight -= 1

    transport = httpx.MockTransport(handler)
    async with (
        httpx.AsyncClient(transport=transport) as webhook_client,
        httpx.AsyncClient(transport=transport, follow_redirects=False) as sub_client,
    ):
        mgr = MCPEventManager(
            event_webhook_url="https://93.184.216.34/static",
            max_concurrency=3,
            webhook_client=webhook_client,
            subscription_client=sub_client,
        )
        secret = _test_secret()
        for i in range(8):
            mgr.subscriptions[f"sub_{i}"] = MCPEventSubscription(
                subscription_id=f"sub_{i}",
                event_name="task.assigned",
                to_agent="dots",
                url=f"https://93.184.216.34/sub/{i}",
                secret=secret,
                refresh_before="2099-01-01T00:00:00Z",
            )

        delivered = await mgr.emit_task_event("dots", "task-sem", "Sem", "Test")
        assert delivered is True
        assert len(received) == 9
        assert "https://93.184.216.34/static" in received
        assert 1 < max_in_flight <= 3


async def test_emit_task_event_slow_subscriber_does_not_block_healthy_subscribers() -> None:
    finished_at: dict[str, float] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/slow"):
            await asyncio.sleep(0.2)
            finished_at[url] = time.perf_counter()
            raise httpx.ReadTimeout("timed out", request=request)
        await asyncio.sleep(0.02)
        finished_at[url] = time.perf_counter()
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as sub_client:
        mgr = MCPEventManager(subscription_client=sub_client)
        secret = _test_secret()
        mgr.subscriptions["sub_slow"] = MCPEventSubscription(
            subscription_id="sub_slow",
            event_name="task.assigned",
            to_agent="dots",
            url="https://93.184.216.34/slow",
            secret=secret,
            refresh_before="2099-01-01T00:00:00Z",
        )
        for i in range(4):
            mgr.subscriptions[f"sub_fast_{i}"] = MCPEventSubscription(
                subscription_id=f"sub_fast_{i}",
                event_name="task.assigned",
                to_agent="dots",
                url=f"https://93.184.216.34/fast/{i}",
                secret=secret,
                refresh_before="2099-01-01T00:00:00Z",
            )

        delivered = await mgr.emit_task_event("dots", "task-iso", "Iso", "Test")
        assert delivered is True
        slow_t = finished_at["https://93.184.216.34/slow"]
        for i in range(4):
            fast_t = finished_at[f"https://93.184.216.34/fast/{i}"]
            assert fast_t < slow_t


async def test_emit_task_event_prunes_404_and_410_with_single_save(tmp_path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/404"):
            return httpx.Response(404)
        if url.endswith("/410"):
            return httpx.Response(410)
        return httpx.Response(200, json={"ok": True})

    subs_file = tmp_path / "mcp_subscriptions.json"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=False
    ) as sub_client:
        mgr = MCPEventManager(
            subscriptions_path=str(subs_file),
            subscription_client=sub_client,
        )
        secret = _test_secret()
        for sub_id, suffix in (
            ("sub_404", "404"),
            ("sub_410", "410"),
            ("sub_ok_1", "ok1"),
            ("sub_ok_2", "ok2"),
        ):
            mgr.subscriptions[sub_id] = MCPEventSubscription(
                subscription_id=sub_id,
                event_name="task.assigned",
                to_agent="dots",
                url=f"https://93.184.216.34/{suffix}",
                secret=secret,
                refresh_before="2099-01-01T00:00:00Z",
            )
        mgr._save_subscriptions()

        save_calls = 0
        orig_save = mgr._save_subscriptions

        def counting_save() -> None:
            nonlocal save_calls
            save_calls += 1
            orig_save()

        mgr._save_subscriptions = counting_save  # type: ignore[method-assign]

        delivered = await mgr.emit_task_event("dots", "task-prune", "Prune", "Test")
        assert delivered is True
        assert save_calls == 1
        assert set(mgr.subscriptions.keys()) == {"sub_ok_1", "sub_ok_2"}

        reloaded = MCPEventManager(subscriptions_path=str(subs_file))
        assert set(reloaded.subscriptions.keys()) == {"sub_ok_1", "sub_ok_2"}


async def test_benchmark_mcp_fanout_scales_with_single_subscriber_delay(monkeypatch) -> None:
    """5 subscribers with 200ms latency each must finish in ~1x delay, not 5x."""
    delay_sec = 0.2
    # Allow only this test to reach its loopback latency fixture.
    monkeypatch.setattr(
        "agentRelay.mcp_server.events.validate_webhook_url",
        lambda url: (httpx.URL(url), "127.0.0.1"),
    )
    num_subscribers = 5
    async with _local_keepalive_server(delay_sec=delay_sec) as (base_url, state):
        mgr = MCPEventManager()
        secret = _test_secret("fanout-secret")
        for i in range(num_subscribers):
            mgr.subscriptions[f"sub_{i}"] = MCPEventSubscription(
                subscription_id=f"sub_{i}",
                event_name="task.assigned",
                to_agent="dots",
                url=f"{base_url}/sub/{i}",
                secret=secret,
                refresh_before="2099-01-01T00:00:00Z",
            )
        try:
            t0 = time.perf_counter()
            delivered = await mgr.emit_task_event("dots", "task-bench", "Bench", "Payload")
            elapsed = time.perf_counter() - t0
        finally:
            await mgr.close()

        assert delivered is True
        requests = state["requests"]
        assert len(requests) == num_subscribers
        # Sequential delivery would take >= 5 * 0.2s = 1.0s; concurrent fan-out is ~0.2s.
        assert elapsed < (delay_sec * num_subscribers) * 0.6

        # Verify Standard Webhooks HMAC signature on every delivered request.
        for req in requests:
            hdrs = req["headers"]
            body_text = req["body"].decode("utf-8")
            expected_sig = sign_standard_webhook(
                secret, hdrs["webhook-id"], hdrs["webhook-timestamp"], body_text
            )
            assert hdrs["webhook-signature"] == expected_sig


async def test_benchmark_bridge_connection_pooling_bounds_tcp_connections() -> None:
    """Repeated webhook calls to the same host must reuse a pooled TCP connection."""
    num_calls = 10
    async with _local_keepalive_server(delay_sec=0.0) as (base_url, state):
        mausbot = MausBotBridge(webhook_url=f"{base_url}/hooks/mausbot", webhook_secret="sec")
        try:
            for i in range(num_calls):
                assert await mausbot._post_webhook({"seq": i}) is True
        finally:
            await mausbot.close()

        assert len(state["requests"]) == num_calls
        assert state["connections"] == 1

        state["connections"] = 0
        state["requests"].clear()

        openbot = OpenBotAlerts(f"{base_url}/hooks/openbot", _test_secret())
        try:
            for i in range(num_calls):
                assert await openbot.send_event({"seq": i}) is True
        finally:
            await openbot.close()

        assert len(state["requests"]) == num_calls
        assert state["connections"] == 1


async def test_callback_error_bodies_are_never_logged(caplog):
    async def handler(request):
        return httpx.Response(500, text="private-callback-marker")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        mgr = MCPEventManager(event_webhook_url="https://example.org/static",
                              subscription_client=client, webhook_client=client)
        mgr.subscriptions["s"] = MCPEventSubscription(
            subscription_id="s", event_name="task.assigned", to_agent="dots",
            url="https://93.184.216.34/sub", secret=_test_secret(),
            refresh_before="2099-01-01T00:00:00Z",
        )
        assert not await mgr.emit_task_event("dots", "id", "title", "text")
    assert caplog.text.count("500") >= 2
    assert "private-callback-marker" not in caplog.text

"""Security tests for UI auth, identity binding, SSRF, concurrency, and rate limits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket

import httpx
import pytest

from agentRelay.auth import AuthenticatedPrincipal
from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.core.schemas import DispatchResult, TaskRead
from agentRelay.mcp_server.events import (
    MCPEventManager,
    redact_webhook_url,
    validate_webhook_url,
)


async def test_ui_and_docs_fail_closed_when_unauthenticated(client: httpx.AsyncClient) -> None:
    # Public health and OAuth discovery remain accessible
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/.well-known/oauth-protected-resource")).status_code == 200

    # Docs & OpenAPI disabled by default
    assert (await client.get("/docs")).status_code == 404
    assert (await client.get("/openapi.json")).status_code == 404
    assert (await client.get("/redoc")).status_code == 404

    # All UI & root routes require authentication
    for method, path in [
        ("GET", "/"),
        ("GET", "/ui"),
        ("GET", "/ui/partials/exchanges"),
        ("GET", "/ui/stream"),
        ("POST", "/ui/dispatch"),
    ]:
        resp = await client.request(method, path, follow_redirects=False)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"

    # Basic Auth and admin Bearer both succeed on /ui
    ok_basic = await client.get("/ui", auth=("test-ui-user", "test-admin-password"))
    assert ok_basic.status_code == 200
    bad_admin = await client.get("/ui", auth=("admin", "test-admin-password"))
    assert bad_admin.status_code == 401
    assert ok_basic.headers["x-content-type-options"] == "nosniff"
    assert ok_basic.headers["x-frame-options"] == "DENY"
    assert ok_basic.headers["referrer-policy"] == "no-referrer"

    ok_bearer = await client.get(
        "/ui", headers={"Authorization": "Bearer test-secret-token"}
    )
    assert ok_bearer.status_code == 200

    # Non-admin agent token cannot access /ui
    denied_agent = await client.get(
        "/ui", headers={"Authorization": "Bearer dots-only-token"}
    )
    assert denied_agent.status_code == 401


async def test_credential_bound_identity_and_recipient_authorization(
    client: httpx.AsyncClient, app_instance
) -> None:
    dots_hdr = {"Authorization": "Bearer dots-only-token"}
    duet_hdr = {"Authorization": "Bearer duet-only-token"}
    admin_hdr = {"Authorization": "Bearer test-secret-token"}

    # Dots token cannot impersonate mausbot in task assignment
    spoof_task = await client.post(
        "/api/tasks",
        headers=dots_hdr,
        json={
            "from_agent": "mausbot",
            "to_agent": "duet",
            "title": "Spoof",
            "instructions": "Impersonate mausbot",
        },
    )
    assert spoof_task.status_code == 403

    # Admin assigns a task to dots
    created = await client.post(
        "/api/tasks",
        headers=admin_hdr,
        json={
            "from_agent": "mausbot",
            "to_agent": "dots",
            "title": "Dots only",
            "instructions": "Only dots can submit this",
            "wake_target": False,
        },
    )
    assert created.status_code == 201
    task_id = created.json()["task"]["id"]

    # Duet cannot submit a task assigned to dots (P1 recipient authz)
    hijack = await client.post(
        f"/api/tasks/{task_id}/submit",
        headers=duet_hdr,
        json={"agent_id": "duet", "result": "Hijacked", "status": "completed"},
    )
    assert hijack.status_code == 403

    # Dots can submit its own task
    ok_submit = await client.post(
        f"/api/tasks/{task_id}/submit",
        headers=dots_hdr,
        json={"agent_id": "dots", "result": "Legit answer", "status": "completed"},
    )
    assert ok_submit.status_code == 200
    assert ok_submit.json()["status"] == "completed"


def test_ssrf_webhook_url_validation(monkeypatch) -> None:
    for bad_url in [
        "http://example.com/hook",
        "file:///etc/passwd",
        "https://127.0.0.1/hook",
        "https://10.0.0.5/hook",
        "https://172.16.0.1/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/hook",
        "https://metadata.internal/hook",
    ]:
        with pytest.raises(ValueError):
            validate_webhook_url(bad_url)

    # Hostname resolving to private IP via DNS must be rejected
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.42", 443))
        ],
    )
    with pytest.raises(ValueError, match="forbidden internal IP"):
        validate_webhook_url("https://rebind.example.com/hook")

    # Public IP passes
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))
        ],
    )
    validate_webhook_url("https://connectors.api.openai.com/webhook/mcp-events/abc")


async def test_concurrent_dispatch_and_double_submit_atomicity(app_instance) -> None:
    router = app_instance.state.router

    class SlowBridge(BaseAgentBridge):
        agent_id = "dots"

        async def wake(self, task: TaskRead) -> DispatchResult:
            await asyncio.sleep(0.15)
            return DispatchResult(
                task_id=task.id,
                agent_id="dots",
                delivered=True,
                status="dispatched",
                delivery_method="slow_test",
            )

        async def healthcheck(self) -> bool:
            return True

    router.register_bridge(SlowBridge())
    task, _ = await router.assign_task(
        from_agent="mausbot",
        to_agent="dots",
        title="Race test",
        instructions="Check atomic transitions",
        wake_target=False,
    )

    # Start slow dispatch concurrently with fast completion
    dispatch_task = asyncio.create_task(router.dispatch(task))
    await asyncio.sleep(0.02)
    await router.submit_task(
        task_id=task.id,
        agent_id="dots",
        result="Done first",
        status="completed",
        caller_principal=AuthenticatedPrincipal(agent_id="dots", is_admin=False),
    )
    await dispatch_task

    final = await router.repository.get_task(task.id)
    assert final is not None
    assert final.status == "completed"

    # Double submit must fail
    with pytest.raises(ValueError, match="already finalized"):
        await router.submit_task(
            task_id=task.id,
            agent_id="dots",
            result="Second submit",
            status="completed",
            caller_principal=AuthenticatedPrincipal(agent_id="dots", is_admin=False),
        )


async def test_oauth_register_rate_limiting(client: httpx.AsyncClient) -> None:
    for _ in range(10):
        resp = await client.post(
            "/oauth/register",
            json={"client_name": "Client", "redirect_uris": ["https://chatgpt.com/cb"]},
        )
        assert resp.status_code == 201

    limited = await client.post(
        "/oauth/register",
        json={"client_name": "Client", "redirect_uris": ["https://chatgpt.com/cb"]},
    )
    assert limited.status_code == 429


async def test_wrong_dashboard_passwords_are_limited(app_instance) -> None:
    def browser(ip):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_instance, client=(ip, 1)),
            base_url="http://testserver")

    good, bad = ("test-ui-user", "test-admin-password"), ("test-ui-user", "wrong-password")
    async with browser("2001:db8::1") as guesser, browser("2001:db8::2") as same_network, \
            browser("203.0.113.9") as owner:
        # A visit without a password, or with the right one, is not an attempt.
        for _ in range(12):
            assert (await guesser.get("/ui")).status_code == 401
            assert (await guesser.get("/ui", auth=good)).status_code == 200
        for _ in range(10):
            assert (await guesser.get("/ui", auth=bad)).status_code == 401
        blocked = await guesser.get("/ui", auth=good)
        assert blocked.status_code == 429 and blocked.headers["retry-after"] == "60"
        assert (await same_network.get("/ui", auth=good)).status_code == 429
        assert (await owner.get("/ui", auth=good)).status_code == 200
        # The wait ends by itself.
        for bucket in app_instance.state.auth_manager._rate_buckets.values():
            for i in range(len(bucket)):
                bucket[i] -= 61
        assert (await guesser.get("/ui", auth=good)).status_code == 200


async def test_unknown_oauth_client_must_choose_an_agent(client, app_instance) -> None:
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    form = {
        "client_id": "new-client",
        "redirect_uri": "https://connect.example.com/cb",
        "code_challenge": challenge.rstrip(b"=").decode(),
    }
    page = await client.get("/oauth/authorize", params=form)
    assert 'value="">Choose an agent' in page.text and "selected" not in page.text

    form["admin_password"] = app_instance.state.auth_manager.settings.hub_oauth_admin_password
    assert (await client.post("/oauth/authorize", data=form)).status_code == 400

    approved = await client.post("/oauth/authorize", data=form | {"agent_id": "muse"})
    token = await client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": approved.headers["location"].split("code=")[1],
        "redirect_uri": form["redirect_uri"],
        "client_id": form["client_id"],
        "code_verifier": verifier,
    })
    principal = app_instance.state.auth_manager.authenticate_bearer(token.json()["access_token"])
    assert principal.agent_id == "muse" and not principal.is_admin


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        (
            "https://localhost/callbacks/SECRET_MARKER_123?token=QUERY_MARKER_456#frag",
            "https://localhost",
        ),
        ("https://example.com:443/callbacks/secret?a=1", "https://example.com"),
        ("http://example.com:80/callbacks/secret", "http://example.com"),
        ("https://example.com:8443/callbacks/secret?a=1", "https://example.com:8443"),
        ("http://127.0.0.1:8800/hooks/id/secret", "http://127.0.0.1:8800"),
        ("https://user:pass@example.com/callbacks/secret", "https://example.com"),
        ("https://[2001:db8::1]/callbacks/secret?a=1", "https://[2001:db8::1]"),
        ("https://[2001:db8::1]:8443/callbacks/secret", "https://[2001:db8::1]:8443"),
        ("https://[::1]:443/callbacks/secret", "https://[::1]"),
        ("HTTPS://Example.COM/Secret", "https://example.com"),
        ("", "<invalid-url>"),
        ("not-a-url", "<invalid-url>"),
        ("/relative/path/secret", "<invalid-url>"),
        ("https:///missing-host/secret", "<invalid-url>"),
        ("https://example.com:notaport/secret", "<invalid-url>"),
        ("https://[::1/malformed", "<invalid-url>"),
    ],
)
def test_redact_webhook_url_edge_cases(raw_url: str, expected: str) -> None:
    assert redact_webhook_url(raw_url) == expected


async def test_mcp_events_subscribe_logs_redacted_webhook_url(
    client: httpx.AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    headers = {"Authorization": "Bearer test-secret-token"}
    with caplog.at_level("INFO", logger="agentRelay.mcp_server.server"):
        resp = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "events/subscribe",
                "params": {
                    "name": "task.assigned",
                    "arguments": {"to_agent": "dots"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://localhost/callbacks/SECRET_MARKER_123?token=QUERY_MARKER_456#FRAG_MARKER",
                        "secret": "whsec_inert_test_secret_value",
                    },
                },
            },
        )
        assert resp.status_code == 200
        assert "error" in resp.json()

        resp_creds = await client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "events/subscribe",
                "params": {
                    "name": "task.assigned",
                    "arguments": {"to_agent": "dots"},
                    "delivery": {
                        "mode": "webhook",
                        "url": "https://alice:superpass@localhost:8443/callbacks/SECRET_MARKER_789",
                        "secret": "whsec_inert_test_secret_value",
                    },
                },
            },
        )
        assert resp_creds.status_code == 200

    assert "MCP RPC method=events/subscribe" in caplog.text
    assert "url=https://localhost" in caplog.text
    assert "url=https://localhost:8443" in caplog.text
    for leaked in (
        "SECRET_MARKER_123",
        "QUERY_MARKER_456",
        "FRAG_MARKER",
        "SECRET_MARKER_789",
        "alice",
        "superpass",
    ):
        assert leaked not in caplog.text


async def test_httpx_webhook_logs_redact_non_hooks_callback_paths(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Ensure mausbot_bridge's httpx log filter is registered.
    import agentRelay.bridges.mausbot_bridge  # noqa: F401

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200, json={"ok": True})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    manager = MCPEventManager()
    callback_url = (
        "https://callbacks.example.com/webhooks/SECRET_MARKER_123?token=QUERY_MARKER_456"
    )
    with caplog.at_level("INFO", logger="httpx"):
        await manager.subscribe_webhook(
            event_name="task.assigned",
            arguments={"to_agent": "dots"},
            url=callback_url,
            secret="whsec_dGVzdHNlY3JldA==",
        )
        delivered = await manager.emit_task_event(
            agent_id="dots",
            task_id="11111111-1111-1111-1111-111111111111",
            title="Test",
            instructions="Check redaction",
        )

    assert delivered is True
    assert "https://callbacks.example.com/***" in caplog.text
    assert "SECRET_MARKER_123" not in caplog.text
    assert "QUERY_MARKER_456" not in caplog.text

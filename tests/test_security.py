"""Security tests for UI auth, identity binding, SSRF, concurrency, and rate limits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import socket

import httpx
import pytest

from agentRelay.auth import AuthenticatedPrincipal
from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.core.schemas import DispatchResult, TaskRead
from agentRelay.mcp_server.events import validate_webhook_url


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
        "https://100.64.0.1/hook",
        "https://172.16.0.1/hook",
        "https://192.168.1.10/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://[::1]/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://[::ffff:100.64.0.1]/hook",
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

    # Hostname resolving to CGNAT IP via DNS must be rejected
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 443))
        ],
    )
    with pytest.raises(ValueError, match="forbidden internal IP"):
        validate_webhook_url("https://cgnat.example.com/hook")

    # Public IP passes and returns parsed URL alongside pinned IP
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.18.32.47", 443))
        ],
    )
    target, pinned_ip = validate_webhook_url(
        "https://connectors.api.openai.com/webhook/mcp-events/abc"
    )
    assert target.host == "connectors.api.openai.com"
    assert pinned_ip == "104.18.32.47"


async def test_mcp_webhook_cgnat_pinning_trust_env_and_dns_rebind(
    client: httpx.AsyncClient, monkeypatch
) -> None:
    import json

    from agentRelay.mcp_server import events as events_module

    dns_state: dict[str, tuple[int, str]] = {
        "rebind.example": (socket.AF_INET, "93.184.216.34"),
        "stable.example": (socket.AF_INET6, "2606:4700:4700::1111"),
    }

    def fake_getaddrinfo(host, port, **kwargs):
        family, ip = dns_state[host]
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    client_init_kwargs: list[dict] = []
    outbound_requests: list[httpx.Request] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        outbound_requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        if body.get("type") == "verification":
            return httpx.Response(200, json={"challenge": body["challenge"]})
        return httpx.Response(200, json={"ok": True})

    real_async_client = httpx.AsyncClient

    def recording_async_client(*args, **kwargs):
        client_init_kwargs.append(kwargs)
        kwargs["transport"] = httpx.MockTransport(mock_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(events_module.httpx, "AsyncClient", recording_async_client)

    dots_hdr = {"Authorization": "Bearer dots-only-token"}
    admin_hdr = {"Authorization": "Bearer test-secret-token"}

    # 1. CGNAT 100.64.0.1 must be rejected before any outbound POST
    cgnat_resp = await client.post(
        "/mcp",
        headers=dots_hdr,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "events/subscribe",
            "params": {
                "name": "task.assigned",
                "arguments": {"to_agent": "dots"},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://100.64.0.1/hook",
                    "secret": "whsec_dGVzdHNlY3JldA==",
                },
            },
        },
    )
    assert cgnat_resp.status_code == 200
    assert "error" in cgnat_resp.json()
    assert outbound_requests == []

    # 2. Public IPv4 subscribe must pin 93.184.216.34, preserve Host/SNI, and set trust_env=False
    sub_ipv4 = await client.post(
        "/mcp",
        headers=dots_hdr,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "events/subscribe",
            "params": {
                "name": "task.assigned",
                "arguments": {"to_agent": "dots"},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://rebind.example:8443/hook",
                    "secret": "whsec_dGVzdHNlY3JldA==",
                },
            },
        },
    )
    assert sub_ipv4.status_code == 200
    assert "result" in sub_ipv4.json()
    assert len(outbound_requests) == 1
    req4 = outbound_requests[0]
    assert str(req4.url) == "https://93.184.216.34:8443/hook"
    assert req4.headers["host"] == "rebind.example:8443"
    assert req4.extensions["sni_hostname"] == "rebind.example"
    assert client_init_kwargs[-1].get("trust_env") is False
    assert client_init_kwargs[-1].get("follow_redirects") is False

    # 3. Public IPv6 subscribe must bracket pinned IPv6 address and preserve Host/SNI
    sub_ipv6 = await client.post(
        "/mcp",
        headers=dots_hdr,
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "events/subscribe",
            "params": {
                "name": "task.assigned",
                "arguments": {"to_agent": "dots"},
                "delivery": {
                    "mode": "webhook",
                    "url": "https://stable.example/hook",
                    "secret": "whsec_dGVzdHNlY3JldA==",
                },
            },
        },
    )
    assert sub_ipv6.status_code == 200
    assert "result" in sub_ipv6.json()
    assert len(outbound_requests) == 2
    req6 = outbound_requests[1]
    assert str(req6.url) == "https://[2606:4700:4700::1111]/hook"
    assert req6.headers["host"] == "stable.example"
    assert req6.extensions["sni_hostname"] == "stable.example"
    assert client_init_kwargs[-1].get("trust_env") is False

    # 4. After rebind.example rebinds to 127.0.0.1, POST /api/tasks must block it
    #    without breaking delivery to stable.example
    outbound_requests.clear()
    client_init_kwargs.clear()
    dns_state["rebind.example"] = (socket.AF_INET, "127.0.0.1")

    created = await client.post(
        "/api/tasks",
        headers=admin_hdr,
        json={
            "from_agent": "mausbot",
            "to_agent": "dots",
            "title": "Rebind check",
            "instructions": "Verify rebound webhook is blocked",
            "wake_target": True,
        },
    )
    assert created.status_code == 201
    assert len(outbound_requests) == 1
    delivered_req = outbound_requests[0]
    assert str(delivered_req.url) == "https://[2606:4700:4700::1111]/hook"
    assert delivered_req.headers["host"] == "stable.example"
    assert delivered_req.extensions["sni_hostname"] == "stable.example"
    assert all(r.headers["host"] != "rebind.example:8443" for r in outbound_requests)
    assert client_init_kwargs[-1].get("trust_env") is False
    assert client_init_kwargs[-1].get("follow_redirects") is False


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

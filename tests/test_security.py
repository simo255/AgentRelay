"""Security tests for UI auth, identity binding, SSRF, concurrency, and rate limits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket
import time
from pathlib import Path

import httpx
import pytest

from agentRelay.auth import (
    OAUTH_MAX_CLIENTS,
    OAUTH_MAX_REDIRECT_URI_LENGTH,
    OAUTH_MAX_REDIRECT_URIS,
    OAUTH_REGISTER_MAX_BODY_BYTES,
    OAUTH_UNAPPROVED_CLIENT_TTL_SEC,
    AccessTokenRecord,
    AuthCodeRecord,
    AuthenticatedPrincipal,
    AuthManager,
    OAuthClient,
    resolve_base_url,
)
from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.config import Settings
from agentRelay.core.agents import agent_from_login_url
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
    # Delivery reuses the verified subscription client.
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



async def test_oauth_register_rejects_oversized_body_and_unbounded_redirect_uris(
    client: httpx.AsyncClient, app_instance
) -> None:
    auth_manager: AuthManager = app_instance.state.auth_manager
    state_path = auth_manager._state_path
    assert state_path is not None

    # Exact regression case: 100 x 10024-char redirect_uris must be rejected with 400 or 413
    uri = "https://example.invalid/" + ("a" * 10000)
    oversized_payload = {
        "client_name": "verify-unbounded-oauth",
        "redirect_uris": [uri] * 100,
    }
    resp = await client.post("/oauth/register", json=oversized_payload)
    assert resp.status_code in (400, 413)
    assert len(auth_manager.clients) == 0
    assert not state_path.exists()

    # Streamed body exceeding 16 KiB without Content-Length must still return 413
    async def oversized_stream():
        chunk = b"a" * 4096
        for _ in range((OAUTH_REGISTER_MAX_BODY_BYTES // 4096) + 2):
            yield chunk

    streamed = await client.post(
        "/oauth/register",
        content=oversized_stream(),
        headers={"content-type": "application/json"},
    )
    assert streamed.status_code == 413

    # Too many redirect_uris (> 10) within body size limit -> 400
    too_many = await client.post(
        "/oauth/register",
        json={
            "client_name": "Many URIs",
            "redirect_uris": [
                f"https://example.invalid/cb/{i}" for i in range(OAUTH_MAX_REDIRECT_URIS + 1)
            ],
        },
    )
    assert too_many.status_code == 400

    # Single overly long redirect_uri (> 2048 chars) within body size limit -> 400
    long_uri = "https://example.invalid/" + ("b" * OAUTH_MAX_REDIRECT_URI_LENGTH)
    too_long = await client.post(
        "/oauth/register",
        json={"client_name": "Long URI", "redirect_uris": [long_uri]},
    )
    assert too_long.status_code == 400

    # Valid registration deduplicates redirect_uris and keeps oauth_state.json small
    valid = await client.post(
        "/oauth/register",
        json={
            "client_name": "Legit MCP Client",
            "redirect_uris": [
                "https://chatgpt.com/connector/oauth/cb",
                "https://chatgpt.com/connector/oauth/cb",
                "http://localhost:8765/callback",
            ],
        },
    )
    assert valid.status_code == 201
    data = valid.json()
    assert data["redirect_uris"] == [
        "https://chatgpt.com/connector/oauth/cb",
        "http://localhost:8765/callback",
    ]
    assert state_path.exists()
    assert state_path.stat().st_size < 4096


async def test_oauth_client_cap_pruning_and_active_token_protection(
    client: httpx.AsyncClient, app_instance
) -> None:
    auth_manager: AuthManager = app_instance.state.auth_manager
    now = time.time()

    # Seed one stale unapproved client and one old client with an active token
    auth_manager.clients["stale-unapproved"] = OAuthClient(
        client_id="stale-unapproved",
        client_name="Stale",
        redirect_uris=["https://example.invalid/stale"],
        created_at=now - OAUTH_UNAPPROVED_CLIENT_TTL_SEC - 60,
        approved=False,
    )
    auth_manager.clients["active-token-client"] = OAuthClient(
        client_id="active-token-client",
        client_name="Active",
        redirect_uris=["https://example.invalid/active"],
        created_at=now - OAUTH_UNAPPROVED_CLIENT_TTL_SEC - 120,
        approved=False,
    )
    auth_manager.access_tokens["tok-active"] = AccessTokenRecord(
        token="tok-active",
        client_id="active-token-client",
        expires_at=now + 3600,
        agent_id="dots",
    )

    # Fill remaining slots up to OAUTH_MAX_CLIENTS with fresh unapproved clients
    base_ts = now - 500
    for i in range(OAUTH_MAX_CLIENTS - 1):
        cid = f"unapproved-{i:03d}"
        auth_manager.clients[cid] = OAuthClient(
            client_id=cid,
            client_name=f"Unapproved {i}",
            redirect_uris=["https://example.invalid/cb"],
            created_at=base_ts + i,
            approved=False,
        )

    # Registering a new client prunes stale client and evicts oldest unapproved client
    resp = await client.post(
        "/oauth/register",
        json={"client_name": "Fresh", "redirect_uris": ["https://chatgpt.com/cb"]},
    )
    assert resp.status_code == 201
    assert "stale-unapproved" not in auth_manager.clients
    assert "unapproved-000" not in auth_manager.clients
    assert "active-token-client" in auth_manager.clients
    assert len(auth_manager.clients) == OAUTH_MAX_CLIENTS

    # If all slots are occupied by approved/active clients, registration fails with 503
    for cl in auth_manager.clients.values():
        cl.approved = True

    full_resp = await client.post(
        "/oauth/register",
        json={"client_name": "Overflow", "redirect_uris": ["https://chatgpt.com/cb"]},
    )
    assert full_resp.status_code == 503
    assert len(auth_manager.clients) == OAUTH_MAX_CLIENTS
    assert "active-token-client" in auth_manager.clients


async def test_ensure_client_enforces_redirect_uri_bounds(
    client: httpx.AsyncClient, app_instance
) -> None:
    auth_manager: AuthManager = app_instance.state.auth_manager
    registered = auth_manager.register_client(
        client_name="Bounded",
        redirect_uris=[
            f"https://example.invalid/cb/{i}" for i in range(OAUTH_MAX_REDIRECT_URIS)
        ],
    )

    # Existing URI is allowed on reconnect
    auth_manager.ensure_client(registered.client_id, "https://example.invalid/cb/0")
    assert len(auth_manager.clients[registered.client_id].redirect_uris) == OAUTH_MAX_REDIRECT_URIS

    # Adding an 11th distinct redirect_uri must be rejected
    with pytest.raises(ValueError, match="redirect_uris"):
        auth_manager.ensure_client(registered.client_id, "https://example.invalid/cb/extra")

    # Overly long redirect_uri must be rejected by both ensure_client and /oauth/authorize
    long_uri = "https://example.invalid/" + ("x" * OAUTH_MAX_REDIRECT_URI_LENGTH)
    with pytest.raises(ValueError, match="maximum length"):
        auth_manager.ensure_client("reconnect-long", long_uri)

    resp = await client.post(
        "/oauth/authorize",
        data={
            "client_id": "reconnect-long",
            "redirect_uri": long_uri,
            "code_challenge": "challenge123",
            "agent_id": "dots",
            "admin_password": auth_manager.settings.hub_oauth_admin_password,
        },
    )
    assert resp.status_code == 400


def test_load_state_backward_compatible_without_created_at(test_settings) -> None:
    state_path = test_settings.oauth_state_path
    legacy_state = {
        "clients": [
            {
                "client_id": "legacy-active",
                "client_name": "Legacy Active",
                "redirect_uris": ["https://chatgpt.com/connector/oauth/cb"],
            },
            {
                "client_id": "legacy-unapproved",
                "client_name": "Legacy Unapproved",
                "redirect_uris": ["https://example.invalid/cb"],
            },
        ],
        "access_tokens": [
            {
                "token": "legacy-tok",
                "client_id": "legacy-active",
                "expires_at": time.time() + 3600,
                "agent_id": "dots",
            }
        ],
    }
    Path(state_path).write_text(json.dumps(legacy_state), encoding="utf-8")

    manager = AuthManager(test_settings)
    assert "legacy-active" in manager.clients
    assert "legacy-unapproved" in manager.clients
    assert manager.clients["legacy-active"].approved is True
    assert manager.clients["legacy-unapproved"].approved is False
    assert manager.clients["legacy-unapproved"].created_at > 0
    assert manager.verify_bearer_token("legacy-tok") is True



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
    assert "https://104.18.32.47/***" in caplog.text
    assert "SECRET_MARKER_123" not in caplog.text
    assert "QUERY_MARKER_456" not in caplog.text



async def test_oauth_register_rejects_spoofed_and_malformed_redirect_uris(
    client: httpx.AsyncClient,
) -> None:
    for bad_uri in [
        "http://localhost.example.invalid/cb",
        "http://localhost@example.com/cb",
        "http://127.0.0.1.example.invalid/cb",
        "http://example.invalid/cb",
        "https://chatgpt.com/cb#fragment",
        "javascript:alert(1)",
        "",
    ]:
        resp = await client.post(
            "/oauth/register",
            json={"client_name": "spoof", "redirect_uris": [bad_uri]},
        )
        assert resp.status_code == 400, f"Expected 400 for {bad_uri!r}, got {resp.status_code}"

    # Valid loopback HTTP URIs (including IPv6 ::1) are accepted
    ok = await client.post(
        "/oauth/register",
        json={
            "client_name": "loopback",
            "redirect_uris": [
                "http://localhost:8080/cb",
                "http://127.0.0.1:8080/cb",
                "http://[::1]:8080/cb",
            ],
        },
    )
    assert ok.status_code == 201


async def test_oauth_authorize_and_token_enforce_redirect_allowlist_and_s256_pkce(
    client: httpx.AsyncClient, app_instance
) -> None:
    admin_password = app_instance.state.auth_manager.settings.hub_oauth_admin_password
    legit_uri = "https://chatgpt.com/connector/oauth/cb"

    reg = await client.post(
        "/oauth/register",
        json={"client_name": "Legit Client", "redirect_uris": [legit_uri]},
    )
    assert reg.status_code == 201
    legit_cid = reg.json()["client_id"]

    # Unregistered non-HTTPS + substring host + plain PKCE must be rejected on GET /oauth/authorize
    r = await client.get(
        "/oauth/authorize",
        params={
            "client_id": "unreg",
            "redirect_uri": "http://example.invalid/chatgpt.com",
            "code_challenge": "x" * 43,
            "code_challenge_method": "plain",
        },
    )
    assert r.status_code == 400

    # Unregistered non-HTTPS redirect_uri must be rejected even with S256
    r = await client.get(
        "/oauth/authorize",
        params={
            "client_id": "unreg",
            "redirect_uri": "http://example.invalid/cb",
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
        },
    )
    assert r.status_code == 400

    # Plain PKCE and empty code_challenge must be rejected on GET /oauth/authorize
    r = await client.get(
        "/oauth/authorize",
        params={
            "client_id": legit_cid,
            "redirect_uri": legit_uri,
            "code_challenge": "x" * 43,
            "code_challenge_method": "plain",
        },
    )
    assert r.status_code == 400

    r = await client.get(
        "/oauth/authorize",
        params={
            "client_id": legit_cid,
            "redirect_uri": legit_uri,
            "code_challenge": "   ",
            "code_challenge_method": "S256",
        },
    )
    assert r.status_code == 400

    # Registered client must not be redirected to or mutated with an unregistered redirect_uri
    for bad_uri in [
        "http://example.invalid/chatgpt.com",
        "https://other.example.invalid/cb",
    ]:
        r = await client.post(
            "/oauth/authorize",
            data={
                "client_id": legit_cid,
                "redirect_uri": bad_uri,
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
                "agent_id": "dots",
                "admin_password": admin_password,
            },
            follow_redirects=False,
        )
        assert r.status_code == 400
    assert app_instance.state.auth_manager.clients[legit_cid].redirect_uris == [legit_uri]

    # Plain PKCE must be rejected on POST /oauth/authorize
    r = await client.post(
        "/oauth/authorize",
        data={
            "client_id": legit_cid,
            "redirect_uri": legit_uri,
            "code_challenge": "x" * 43,
            "code_challenge_method": "plain",
            "agent_id": "dots",
            "admin_password": admin_password,
        },
        follow_redirects=False,
    )
    assert r.status_code == 400

    # Plain PKCE must also be rejected on POST /oauth/token even if a plain code record exists
    plain_code = "plain-method-auth-code"
    app_instance.state.auth_manager.auth_codes[plain_code] = AuthCodeRecord(
        code=plain_code,
        client_id=legit_cid,
        redirect_uri=legit_uri,
        code_challenge="x" * 43,
        code_challenge_method="plain",
        expires_at=9999999999.0,
        agent_id="dots",
    )
    tok = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": plain_code,
            "redirect_uri": legit_uri,
            "client_id": legit_cid,
            "code_verifier": "x" * 43,
        },
    )
    assert tok.status_code == 400


def test_agent_from_login_url_matches_parsed_https_hostname_only() -> None:
    assert agent_from_login_url("https://chatgpt.com/connector/oauth/cb") == "dots"
    assert agent_from_login_url("https://auth.openai.com/cb") == "dots"
    assert agent_from_login_url("https://example.invalid/chatgpt.com") is None
    assert agent_from_login_url("https://example.invalid/?next=chatgpt.com") is None
    assert agent_from_login_url("https://evilchatgpt.com/cb") is None
    assert agent_from_login_url("https://chatgpt.com@example.invalid/cb") is None
    assert agent_from_login_url("http://chatgpt.com/cb") is None
    assert agent_from_login_url("https://[invalid/cb") is None
    assert agent_from_login_url("") is None


async def test_forwarded_headers_rejected_by_default_across_endpoints(
    client: httpx.AsyncClient,
) -> None:
    # OAuth authorization server metadata must not reflect untrusted host or fake scheme.
    as_meta = await client.get(
        "/.well-known/oauth-authorization-server",
        headers={
            "X-Forwarded-Host": "untrusted.example.invalid",
            "X-Forwarded-Proto": "fakeproto",
        },
    )
    assert as_meta.status_code == 200
    as_json = as_meta.json()
    assert as_json["issuer"] == "http://testserver"
    assert as_json["authorization_endpoint"] == "http://testserver/oauth/authorize"
    assert "untrusted.example.invalid" not in str(as_json)
    assert "fakeproto://" not in str(as_json)

    # OAuth protected resource metadata must also fall back to hub_base_url.
    pr_meta = await client.get(
        "/.well-known/oauth-protected-resource",
        headers={
            "X-Forwarded-Host": "untrusted.example.invalid",
            "X-Forwarded-Proto": "fakeproto",
        },
    )
    assert pr_meta.status_code == 200
    pr_json = pr_meta.json()
    assert pr_json["resource"] == "http://testserver/mcp"
    assert pr_json["authorization_servers"] == ["http://testserver"]

    # Unauthenticated POST /mcp must not allow quote breakout in WWW-Authenticate.
    mcp_resp = await client.post(
        "/mcp",
        headers={
            "X-Forwarded-Host": 'untrusted.example.invalid" realm="injected',
            "X-Forwarded-Proto": "https",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert mcp_resp.status_code == 401
    www_auth = mcp_resp.headers["www-authenticate"]
    assert www_auth == 'Bearer resource_metadata="http://testserver/.well-known/oauth-protected-resource"'
    assert 'realm="injected' not in www_auth

    # Authenticated GET /ui must not render untrusted host or fake scheme in setup guides.
    ui_resp = await client.get(
        "/ui",
        auth=("test-ui-user", "test-admin-password"),
        headers={
            "X-Forwarded-Host": "untrusted.example.invalid",
            "X-Forwarded-Proto": "fakeproto",
        },
    )
    assert ui_resp.status_code == 200
    assert "fakeproto://untrusted.example.invalid/mcp" not in ui_resp.text
    assert "http://testserver/mcp" in ui_resp.text


async def test_trusted_proxy_and_allowlist_enforcement(app_instance) -> None:
    app_instance.state.settings.trusted_proxies = "10.0.0.0/24"
    app_instance.state.settings.allowed_hosts = "public.example.com"

    def client_from(ip: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_instance, client=(ip, 12345)),
            base_url="http://testserver",
        )

    headers = {"X-Forwarded-Host": "public.example.com", "X-Forwarded-Proto": "https"}

    # Untrusted peer cannot spoof forwarded headers even for an allowlisted host.
    async with client_from("203.0.113.10") as untrusted:
        meta = await untrusted.get("/.well-known/oauth-authorization-server", headers=headers)
        assert meta.json()["issuer"] == "http://testserver"
        mcp = await untrusted.post("/mcp", headers=headers, json={})
        assert mcp.status_code == 401
        assert (
            mcp.headers["www-authenticate"]
            == 'Bearer resource_metadata="http://testserver/.well-known/oauth-protected-resource"'
        )
        ui = await untrusted.get(
            "/ui", auth=("test-ui-user", "test-admin-password"), headers=headers
        )
        assert "https://public.example.com/mcp" not in ui.text
        assert "http://testserver/mcp" in ui.text

    # Trusted proxy peer with allowlisted host and valid scheme is honored.
    async with client_from("10.0.0.42") as trusted:
        meta = await trusted.get("/.well-known/oauth-authorization-server", headers=headers)
        assert meta.json()["issuer"] == "https://public.example.com"
        mcp = await trusted.post("/mcp", headers=headers, json={})
        assert mcp.status_code == 401
        assert (
            mcp.headers["www-authenticate"]
            == 'Bearer resource_metadata="https://public.example.com/.well-known/oauth-protected-resource"'
        )
        ui = await trusted.get(
            "/ui", auth=("test-ui-user", "test-admin-password"), headers=headers
        )
        assert "https://public.example.com/mcp" in ui.text

        # Even from a trusted proxy, invalid scheme falls back to hub_base_url.
        bad_proto = await trusted.get(
            "/.well-known/oauth-authorization-server",
            headers={"X-Forwarded-Host": "public.example.com", "X-Forwarded-Proto": "javascript"},
        )
        assert bad_proto.json()["issuer"] == "http://testserver"


def test_resolve_base_url_syntax_and_allowlist_edge_cases() -> None:
    cfg = Settings(
        hub_base_url="https://primary.example.com",
        trusted_proxies="127.0.0.1,::1,10.0.0.0/8,not-an-ip",
        allowed_hosts="alt.example.com, 192.0.2.5, [2001:db8::1]",
    )
    fallback = "https://primary.example.com"

    # Valid hostname, IPv4, IPv6, ports, case normalization, comma-separated values, mapped IPv6
    assert (
        resolve_base_url(
            {
                b"x-forwarded-host": b"ALT.EXAMPLE.COM:8443, internal",
                b"x-forwarded-proto": b"HTTPS, http",
            },
            "http",
            fallback,
            client_host="10.1.2.3",
            settings=cfg,
        )
        == "https://alt.example.com:8443"
    )
    assert (
        resolve_base_url(
            {b"x-forwarded-host": b"192.0.2.5:8080", b"x-forwarded-proto": b"http"},
            "http",
            fallback,
            client_host="::ffff:127.0.0.1",
            settings=cfg,
        )
        == "http://192.0.2.5:8080"
    )
    assert (
        resolve_base_url(
            {b"x-forwarded-host": b"[2001:0db8::1]:443", b"x-forwarded-proto": b"https"},
            "http",
            fallback,
            client_host="::1",
            settings=cfg,
        )
        == "https://[2001:db8::1]:443"
    )

    # Malformed hosts, quote injection, invalid ports, invalid schemes all fall back
    for bad_host in [
        b'primary.example.com" realm="injected',
        b"primary.example.com/evil",
        b"primary.example.com evil",
        b"user@primary.example.com",
        b"primary.example.com\r\nX-Injected: 1",
        b"primary.example.com:0",
        b"primary.example.com:080",
        b"primary.example.com:65536",
        b"primary.example.com:abc",
        b"primary.example.com:",
        b"999.0.0.1",
        b"[:::1]",
        b"2001:db8::1",
        b"",
    ]:
        assert (
            resolve_base_url(
                {b"x-forwarded-host": bad_host, b"x-forwarded-proto": b"https"},
                "http",
                fallback,
                client_host="127.0.0.1",
                settings=cfg,
            )
            == fallback
        ), f"Expected fallback for bad host {bad_host!r}"

    for bad_proto in [b"fakeproto", b"javascript", b"ftp", b"https\r\n", b""]:
        assert (
            resolve_base_url(
                {b"x-forwarded-host": b"primary.example.com", b"x-forwarded-proto": bad_proto},
                "http",
                fallback,
                client_host="127.0.0.1",
                settings=cfg,
            )
            == fallback
        ), f"Expected fallback for bad proto {bad_proto!r}"

    # When settings is None, fail closed to fallback host only and ignore X-Forwarded-*
    assert (
        resolve_base_url(
            {b"x-forwarded-host": b"evil.example.com", b"host": b"primary.example.com"},
            "https",
            fallback,
            client_host="127.0.0.1",
        )
        == "https://primary.example.com"
    )
    assert (
        resolve_base_url(
            {b"host": b"evil.example.com"},
            "https",
            fallback,
            client_host="127.0.0.1",
        )
        == fallback
    )


async def test_csrf_secondary_origin_requires_trusted_peer(app_instance):
    settings = app_instance.state.settings
    settings.trusted_proxies = "10.0.0.42"
    settings.allowed_hosts = "public.example.com"
    for peer, origin, expected in [
        ("10.0.0.42", "https://public.example.com", 200),
        ("203.0.113.1", "https://public.example.com", 403),
        ("10.0.0.42", "https://[", 403),
    ]:
        transport = httpx.ASGITransport(app=app_instance, client=(peer, 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            response = await ac.post(
                "/ui/dispatch", auth=("test-ui-user", "test-admin-password"),
                headers={"X-Forwarded-Host": "public.example.com",
                         "X-Forwarded-Proto": "https", "Origin": origin},
                data={"from_agent": "mausbot", "to_agent": "duet",
                      "title": "proxy", "instructions": "check"},
            )
            assert response.status_code == expected


async def test_approved_client_capacity_can_expand_without_eviction(app_instance):
    manager = app_instance.state.auth_manager
    manager.settings.oauth_max_clients = 1
    first = manager.register_client("one", ["https://example.org/one"])
    first.approved = True
    manager.settings.oauth_max_clients = 2
    manager.register_client("two", ["https://example.org/two"])
    assert len(manager.clients) == 2 and first.client_id in manager.clients

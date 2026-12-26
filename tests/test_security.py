"""Security tests for UI auth, identity binding, SSRF, concurrency, and rate limits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import socket

import httpx
import pytest

from agentRelay.auth import AuthenticatedPrincipal, resolve_base_url
from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.config import Settings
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

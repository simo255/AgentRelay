"""Security tests for UI auth, identity binding, SSRF, concurrency, and rate limits."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import socket

import httpx
import pytest

from agentRelay.auth import AuthCodeRecord, AuthenticatedPrincipal
from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.core.agents import agent_from_login_url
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

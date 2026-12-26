"""Tests for the MCP tools, Bearer auth, OAuth 2.1 PKCE, and /mcp Streamable HTTP."""

import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy import event


async def test_task_mcp_tools(app_instance) -> None:
    bundle = app_instance.state.mcp_bundle

    # task_assign + task_list
    assigned = await bundle.task_assign(
        from_agent="mausbot",
        to_agent="duet",
        title="Review spec",
        instructions="Check architecture entry",
        wake_target=True,
    )
    assert assigned["task_id"]
    assert assigned["delivery_method"] == "mcp_inbox"

    listed = await bundle.task_list(agent_id="duet", status="queued")
    assert len(listed) == 1
    assert listed[0]["task"]["id"] == assigned["task_id"]

    # task_submit
    submitted = await bundle.task_submit(
        task_id=assigned["task_id"],
        agent_id="duet",
        result="Spec looks solid",
        status="completed",
    )
    assert submitted["status"] == "completed"
    assert submitted["result"] == "Spec looks solid"

    # hub_status
    status_data = await bundle.hub_status()
    agent_ids = {a["id"] for a in status_data["agents"]}
    assert agent_ids == {"mausbot", "dots", "duet", "gemini", "grok", "muse"}
    assert status_data["total_pending_tasks"] == 0


async def test_grok_mcp_inbox_and_aliases(app_instance) -> None:
    from agentRelay.auth import AuthenticatedPrincipal, current_principal
    from agentRelay.core.agents import agent_from_login_url, normalize_agent

    assert normalize_agent("xai") == "grok"
    assert agent_from_login_url("https://grok.com/connectors-oauth-exchange-code/") == "grok"

    bundle = app_instance.state.mcp_bundle
    token = current_principal.set(AuthenticatedPrincipal("grok"))
    try:
        outbound = await bundle.task_assign(
            from_agent="grok",
            to_agent="mausbot",
            title="Note from Grok",
            instructions="Check this link",
            wake_target=True,
        )
        assert outbound["task_id"]
    finally:
        current_principal.reset(token)

    inbound = await bundle.task_assign(
        from_agent="mausbot",
        to_agent="grok",
        title="Question for Grok",
        instructions="Summarize this",
        wake_target=True,
    )
    assert inbound["delivery_method"] == "mcp_inbox"

    token = current_principal.set(AuthenticatedPrincipal("grok"))
    try:
        listed = await bundle.task_list(agent_id="grok")
        assert len(listed) == 1
        assert listed[0]["task"]["id"] == inbound["task_id"]

        submitted = await bundle.task_submit(
            task_id=inbound["task_id"],
            agent_id="grok",
            result="Summary ready",
            status="completed",
        )
        assert submitted["status"] == "completed"
        assert submitted["result"] == "Summary ready"
    finally:
        current_principal.reset(token)


async def test_exposed_tools_and_stale_arguments(app_instance) -> None:
    server = app_instance.state.mcp_bundle.server
    assert {t.name for t in await server.list_tools()} == {
        "task_assign", "task_list", "task_submit", "task_progress", "hub_status", "file_send",
        "file_read", "mausbot_list_bots", "mausbot_coordinate", "mausbot_assignment_status",
        "group_history",
    }
    # A client with a cached schema may still send arguments that no longer exist.
    await server.call_tool("task_assign", {
        "from_agent": "dots", "to_agent": "duet", "title": "Old", "instructions": "x",
        "context_keys": ["a"],
    })
    assert len(await app_instance.state.mcp_bundle.task_list("duet")) == 1


async def test_mcp_http_auth_and_oauth_pkce_flow(client: httpx.AsyncClient) -> None:
    # Unauthenticated request to /mcp (no trailing slash) must return 401 directly (not 307)
    unauth = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        follow_redirects=False,
    )
    assert unauth.status_code == 401
    assert "resource_metadata=" in unauth.headers.get("www-authenticate", "")

    # Discovery metadata endpoints (including /mcp scoped & openid-configuration)
    prm = await client.get("/.well-known/oauth-protected-resource")
    assert prm.status_code == 200
    assert prm.json()["resource"] == "http://testserver/mcp"

    prm_mcp = await client.get("/.well-known/oauth-protected-resource/mcp")
    assert prm_mcp.status_code == 200
    assert prm_mcp.json()["resource"] == "http://testserver/mcp"

    asm = await client.get("/.well-known/oauth-authorization-server")
    assert asm.status_code == 200
    assert asm.json()["token_endpoint"] == "http://testserver/oauth/token"

    oidc = await client.get("/.well-known/openid-configuration")
    assert oidc.status_code == 200
    assert oidc.json()["token_endpoint"] == "http://testserver/oauth/token"

    # Dynamic client registration (RFC 7591)
    reg = await client.post(
        "/oauth/register",
        json={"client_name": "Claude Duet", "redirect_uris": ["https://claude.ai/callback"]},
    )
    assert reg.status_code == 201
    client_id = reg.json()["client_id"]

    # PKCE S256 challenge
    code_verifier = "test-pkce-verifier-string-with-sufficient-entropy-123456"
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    # Wrong admin password rejected
    bad_auth = await client.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": "https://claude.ai/callback",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "admin_password": "wrong-password",
        },
        follow_redirects=False,
    )
    assert bad_auth.status_code == 403

    # Correct admin password issues authorization code
    good_auth = await client.post(
        "/oauth/authorize",
        data={
            "client_id": client_id,
            "redirect_uri": "https://claude.ai/callback",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": "xyz",
            "admin_password": "test-admin-password",
        },
        follow_redirects=False,
    )
    assert good_auth.status_code == 302
    location = good_auth.headers["location"]
    qs = parse_qs(urlparse(location).query)
    auth_code = qs["code"][0]
    assert qs["state"][0] == "xyz"

    # Exchange code for Bearer token
    tok = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": "https://claude.ai/callback",
            "client_id": client_id,
            "code_verifier": code_verifier,
        },
    )
    assert tok.status_code == 200
    access_token = tok.json()["access_token"]

    # Use OAuth access token on Streamable HTTP /mcp initialize
    init_resp = await client.post(
        "/mcp/",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0"},
            },
        },
    )
    assert init_resp.status_code == 200
    init_result = init_resp.json()["result"]
    assert init_result["serverInfo"]["name"] == "AgentRelay"
    assert init_result["capabilities"]["events"] == {}
    assert init_result["capabilities"]["extensions"]["io.modelcontextprotocol/events"] == {}

    # Negotiating MCP 2.0 (2026-07-28) must preserve protocolVersion
    init_2026 = await client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
        },
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {
                "protocolVersion": "2026-07-28",
                "capabilities": {},
                "clientInfo": {"name": "pytest-client", "version": "1.0"},
            },
        },
    )
    assert init_2026.status_code == 200
    assert init_2026.json()["result"]["protocolVersion"] == "2026-07-28"

    # MCP 2.0 server/discover must also advertise events capability
    disc = await client.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "mcp-method": "server/discover",
        },
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "server/discover",
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {},
                }
            },
        },
    )
    assert disc.status_code == 200
    disc_caps = disc.json()["result"]["capabilities"]
    assert disc_caps["events"] == {}
    assert disc_caps["extensions"]["io.modelcontextprotocol/events"] == {}


async def test_oauth_persistence_and_unknown_client_reconnect(
    client: httpx.AsyncClient, test_settings
) -> None:
    from agentRelay.auth import AuthManager

    # Reconnect with a client_id not currently in memory (e.g. after server restart)
    code_verifier = "reconnect-verifier-string-with-enough-entropy-7890"
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    form_page = await client.get(
        "/oauth/authorize",
        params={
            "client_id": "persisted-chatgpt-client",
            "redirect_uri": "https://chatgpt.com/connector/oauth/cb",
            "response_type": "code",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": "reconn",
        },
    )
    assert form_page.status_code == 200
    assert "persisted-chatgpt-client" in form_page.text

    auth_resp = await client.post(
        "/oauth/authorize",
        data={
            "client_id": "persisted-chatgpt-client",
            "redirect_uri": "https://chatgpt.com/connector/oauth/cb",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": "reconn",
            "admin_password": "test-admin-password",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code == 302
    code = parse_qs(urlparse(auth_resp.headers["location"]).query)["code"][0]

    tok = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "https://chatgpt.com/connector/oauth/cb",
            "client_id": "persisted-chatgpt-client",
            "code_verifier": code_verifier,
        },
    )
    assert tok.status_code == 200
    access_token = tok.json()["access_token"]

    # Simulate service restart by constructing a fresh AuthManager from disk
    reloaded = AuthManager(test_settings)
    assert "persisted-chatgpt-client" in reloaded.clients
    assert reloaded.verify_bearer_token(access_token) is True



async def test_mcp_body_size_limit_end_to_end(test_settings) -> None:
    from agentRelay.main import create_app

    limit = 256
    limited_settings = test_settings.model_copy(update={"mcp_max_body_bytes": limit})
    app = create_app(limited_settings)
    agent_headers = {"Authorization": "Bearer dots-only-token"}

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            # Normal request under the limit succeeds
            ok = await ac.post(
                "/mcp",
                headers=agent_headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "events/list"},
            )
            assert ok.status_code == 200
            assert ok.json()["result"]["resultType"] == "complete"

            # Exact boundary size succeeds
            base_payload = b'{"jsonrpc":"2.0","id":2,"method":"events/list"}'
            exact_body = b" " * (limit - len(base_payload)) + base_payload
            assert len(exact_body) == limit
            exact = await ac.post(
                "/mcp",
                headers={**agent_headers, "Content-Type": "application/json"},
                content=exact_body,
            )
            assert exact.status_code == 200
            assert exact.json()["result"]["resultType"] == "complete"

            # Oversized Content-Length request is rejected with 413
            oversized_body = b" " * (limit - len(base_payload) + 1) + base_payload
            too_big = await ac.post(
                "/mcp",
                headers={**agent_headers, "Content-Type": "application/json"},
                content=oversized_body,
            )
            assert too_big.status_code == 413
            assert too_big.json() == {
                "error": "payload_too_large",
                "detail": "MCP request body exceeds maximum size",
            }

            # Oversized chunked request without Content-Length is rejected with 413
            async def oversized_chunks():
                for _ in range(10):
                    yield b" " * 64
                yield base_payload

            chunked = await ac.post(
                "/mcp",
                headers={**agent_headers, "Content-Type": "application/json"},
                content=oversized_chunks(),
            )
            assert chunked.status_code == 413
            assert chunked.json() == {
                "error": "payload_too_large",
                "detail": "MCP request body exceeds maximum size",
            }


async def test_mcp_events_middleware_body_limit_edge_cases(tmp_path) -> None:
    import json

    from agentRelay.mcp_server.events import MCPEventManager
    from agentRelay.mcp_server.server import MCPEventsMiddleware

    downstream_calls = 0

    async def downstream_app(scope, receive, send) -> None:
        nonlocal downstream_calls
        downstream_calls += 1
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})

    event_manager = MCPEventManager(subscriptions_path=str(tmp_path / "subs.json"))
    middleware = MCPEventsMiddleware(downstream_app, event_manager, max_body_bytes=64)

    async def run_request(headers: list[tuple[bytes, bytes]], chunks: list[bytes]):
        sent: list[dict] = []
        reads = 0

        async def receive():
            nonlocal reads
            if reads < len(chunks):
                chunk = chunks[reads]
                reads += 1
                return {
                    "type": "http.request",
                    "body": chunk,
                    "more_body": reads < len(chunks),
                }
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp/",
            "headers": headers,
        }
        await middleware(scope, receive, send)
        status = next(m["status"] for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return status, json.loads(body.decode("utf-8")), reads

    # 1. Oversized Content-Length rejects before reading any body or calling downstream
    status, payload, reads = await run_request(
        headers=[(b"content-length", b"100")],
        chunks=[b"x" * 100],
    )
    assert status == 413
    assert payload["error"] == "payload_too_large"
    assert reads == 0
    assert downstream_calls == 0

    # 2. Chunked request without Content-Length stops reading as soon as limit is exceeded
    status, payload, reads = await run_request(
        headers=[],
        chunks=[b"a" * 40, b"b" * 40, b"c" * 40],
    )
    assert status == 413
    assert payload["error"] == "payload_too_large"
    assert reads == 2
    assert downstream_calls == 0

    # 3. Invalid Content-Length falls back to streaming counter: under-limit reaches downstream
    status, payload, reads = await run_request(
        headers=[(b"content-length", b"not-a-number")],
        chunks=[b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'],
    )
    assert status == 200
    assert payload == {"ok": True}
    assert downstream_calls == 1

    # 4. Invalid Content-Length falls back to streaming counter: over-limit returns 413
    status, payload, reads = await run_request(
        headers=[(b"content-length", b"invalid")],
        chunks=[b"a" * 33, b"b" * 33],
    )
    assert status == 413
    assert payload["error"] == "payload_too_large"
    assert downstream_calls == 1

async def test_task_list_batches_mark_listed_and_preserves_concurrent_steer(app_instance) -> None:
    repo = app_instance.state.repository
    bundle = app_instance.state.mcp_bundle
    sync_engine = app_instance.state.engine.sync_engine
    await app_instance.state.router.close()

    t1 = await repo.create_task("mausbot", "dots", "t1", "first", notify_origin=False)
    t2 = await repo.create_task("mausbot", "dots", "t2", "second", notify_origin=False)
    t3 = await repo.create_task("mausbot", "dots", "t3", "third", notify_origin=False)
    assert await repo.steer(t1.id, "correction 1")
    assert await repo.steer(t2.id, "correction 2")
    assert await repo.steer(t3.id, "correction 3")

    # Listing all three steered tasks executes only a single UPDATE statement.
    statements: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _executemany):
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        listed = await bundle.task_list(agent_id="dots")
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)

    assert len(listed) == 3
    updates = [s for s in statements if s.lstrip().upper().startswith("UPDATE")]
    assert len(updates) == 1
    assert not await repo.needs_reread(t1.id)
    assert not await repo.needs_reread(t2.id)
    assert not await repo.needs_reread(t3.id)

    # Concurrent steer after snapshot: mark_listed_batch clears only tasks matching snapshot.
    assert await repo.steer(t1.id, "follow-up A")
    assert await repo.steer(t2.id, "follow-up B")
    snap_t1 = await repo.get_task(t1.id)
    snap_t2 = await repo.get_task(t2.id)
    assert snap_t1 is not None and snap_t2 is not None

    # t2 receives another correction after the snapshot was taken.
    assert await repo.steer(t2.id, "follow-up B2")

    batch_statements: list[str] = []

    def record_batch(_conn, _cursor, statement, _params, _context, _executemany):
        batch_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record_batch)
    try:
        await repo.mark_listed_batch(
            [(snap_t1.id, snap_t1.instructions), (snap_t2.id, snap_t2.instructions)]
        )
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_batch)

    assert len(batch_statements) == 1
    assert batch_statements[0].lstrip().upper().startswith("UPDATE")
    assert not await repo.needs_reread(t1.id)
    assert await repo.needs_reread(t2.id)

    # Empty batch executes 0 statements.
    empty_statements: list[str] = []

    def record_empty(_conn, _cursor, statement, _params, _context, _executemany):
        empty_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record_empty)
    try:
        await repo.mark_listed_batch([])
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_empty)
    assert empty_statements == []

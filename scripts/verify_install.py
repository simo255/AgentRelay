"""Verify an AgentRelay installation and confirm a two-agent round-trip exchange.

Examples:
    python scripts/verify_install.py --smoke
    python scripts/verify_install.py --base-url https://relay.example.com --token "$HUB_API_TOKEN"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx


def _parse_mcp_body(response: httpx.Response) -> dict[str, Any]:
    """Decode either JSON or Server-Sent Events responses from /mcp."""
    ctype = response.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in response.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
    return response.json()


async def _rpc(
    client: httpx.AsyncClient,
    base_url: str,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        **(extra_headers or {}),
    }
    payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    resp = await client.post(
        f"{base_url.rstrip('/')}/mcp",
        headers=headers,
        json=payload,
        follow_redirects=False,
    )
    assert resp.status_code == 200, f"{method} returned HTTP {resp.status_code}: {resp.text}"
    body = _parse_mcp_body(resp)
    assert "error" not in body, f"{method} returned JSON-RPC error: {body['error']}"
    return body["result"]


async def verify_http(
    client: httpx.AsyncClient,
    base_url: str,
    token: str,
    check_roundtrip: bool = False,
) -> None:
    """Validate core endpoints, MCP 2.0 events, and optionally a full agent exchange."""
    base = base_url.rstrip("/")

    for path in (
        "/health",
        "/.well-known/oauth-protected-resource",
        "/.well-known/openid-configuration",
    ):
        resp = await client.get(f"{base}{path}")
        assert resp.status_code == 200, f"GET {path} returned {resp.status_code}"

    # /mcp without trailing slash must not redirect (307 breaks strict MCP clients).
    unauth = await client.post(
        f"{base}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        follow_redirects=False,
    )
    assert unauth.status_code == 401, f"Unauthenticated POST /mcp returned {unauth.status_code}"

    disc = await _rpc(
        client,
        base,
        token,
        "server/discover",
        {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        },
        extra_headers={
            "MCP-Protocol-Version": "2026-07-28",
            "mcp-method": "server/discover",
        },
    )
    assert "events" in disc.get("capabilities", {}), "server/discover missing capabilities.events"

    ev = await _rpc(client, base, token, "events/list", req_id=2)
    event_names = [item.get("name") for item in ev.get("events", [])]
    assert "task.assigned" in event_names, f"task.assigned not in events/list: {event_names}"

    if check_roundtrip:
        await _verify_roundtrip(client, base, token)


def _tool_payload(result: dict[str, Any]) -> Any:
    """Extract the Python value returned by an MCP tools/call result."""
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and "result" in structured:
        return structured["result"]
    if structured is not None:
        return structured
    return json.loads(result["content"][0]["text"])


async def _verify_roundtrip(client: httpx.AsyncClient, base: str, token: str) -> None:
    """Send a task from mausbot to duet, read it, submit a reply, and confirm completion."""
    marker = "agentrelay-verify-ok"
    assigned = await _rpc(
        client,
        base,
        token,
        "tools/call",
        {
            "name": "task_assign",
            "arguments": {
                "to_agent": "duet",
                "title": "Install verification",
                "instructions": f"Reply with {marker}",
                "from_agent": "mausbot",
            },
        },
        req_id=3,
    )
    assigned_data = _tool_payload(assigned)
    task_id = assigned_data["task_id"]

    inbox = await _rpc(
        client,
        base,
        token,
        "tools/call",
        {"name": "task_list", "arguments": {"agent_id": "duet", "status": "pending"}},
        req_id=4,
    )
    inbox_items = _tool_payload(inbox)
    ids = [item["task"]["id"] for item in inbox_items]
    assert task_id in ids, f"Task {task_id} not visible in duet inbox: {ids}"

    await _rpc(
        client,
        base,
        token,
        "tools/call",
        {
            "name": "task_submit",
            "arguments": {"task_id": task_id, "agent_id": "duet", "result": marker},
        },
        req_id=5,
    )

    sent = await _rpc(
        client,
        base,
        token,
        "tools/call",
        {"name": "task_list", "arguments": {"agent_id": "mausbot", "status": "sent"}},
        req_id=6,
    )
    sent_items = _tool_payload(sent)
    matched = [item["task"] for item in sent_items if item["task"]["id"] == task_id]
    assert matched, f"Completed task {task_id} not returned in mausbot sent list"
    assert matched[0].get("result") == marker, f"Unexpected reply: {matched[0]}"


async def run_smoke() -> None:
    """Start an isolated in-process AgentRelay instance and run the full check."""
    from agentRelay.config import Settings
    from agentRelay.main import create_app

    with tempfile.TemporaryDirectory(prefix="agentrelay-verify-") as tmp:
        tmp_path = Path(tmp)
        db_file = tmp_path / "verify.db"
        cfg = Settings(
            hub_base_url="http://testserver",
            hub_api_token="verify-smoke-token-123456",
            hub_oauth_admin_password="verify-smoke-admin-123456",
            ui_username="admin",
            ui_password="verify-smoke-ui-123456",
            oauth_state_path=str(tmp_path / "oauth_state.json"),
            files_path=str(tmp_path / "files"),
            database_url=f"sqlite+aiosqlite:///{db_file.as_posix()}",
            mcp_subscriptions_path=str(tmp_path / "mcp_subscriptions.json"),
            alerts_enabled=False,
        )
        app = create_app(cfg)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver", timeout=15.0
            ) as client:
                await verify_http(client, "http://testserver", cfg.hub_api_token, True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify an AgentRelay installation.")
    parser.add_argument(
        "--smoke",
        action="store_true",
        help="Run an isolated local in-process check including a two-agent exchange.",
    )
    parser.add_argument("--base-url", default=os.getenv("HUB_BASE_URL", ""))
    parser.add_argument("--token", default=os.getenv("HUB_API_TOKEN", ""))
    parser.add_argument(
        "--roundtrip",
        action="store_true",
        help="Also send, read, and reply to a verification task between two agents.",
    )
    args = parser.parse_args(argv)

    if args.smoke:
        asyncio.run(run_smoke())
        print("OK: local smoke check and two-agent round-trip passed.")
        return 0

    if not args.base_url or not args.token:
        parser.error("Provide --base-url and --token (or pass --smoke).")

    async def _run_remote() -> None:
        async with httpx.AsyncClient(timeout=15.0) as client:
            await verify_http(client, args.base_url, args.token, args.roundtrip)

    asyncio.run(_run_remote())
    print("OK: AgentRelay verification passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Tests for GET /api/agents/{agent_id}/status, /status ACP command, and usage_update."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx

from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore


async def test_agent_status_endpoint_returns_muse_quota_and_404(
    client: httpx.AsyncClient, app_instance
) -> None:
    headers = {"Authorization": "Bearer test-secret-token"}
    missing = await client.get("/api/agents/does-not-exist/status", headers=headers)
    assert missing.status_code == 404

    muse = app_instance.state.bridges["muse"]
    muse.quota = {
        "percent": 84,
        "plan": "Pro",
        "reset": time.time() + 7200,
        "status": "OK",
        "topup_label": None,
    }
    resp = await client.get("/api/agents/muse/status", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["agent_id"] == "muse"
    assert data["pending_tasks"] == 0
    assert data["issue"] == "muse_quota_high"
    assert "most of its quota" in (data["issue_title"] or "")
    assert data["quota"]["percent"] == 84
    assert "84% used" in data["quota"]["text"]
    assert "Pro" in data["quota"]["text"]
    assert data["version"]


async def test_status_command_emits_usage_update_for_muse(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    muse = app_instance.state.bridges["muse"]
    muse.quota = {
        "percent": 68,
        "plan": "Pro",
        "reset": time.time() + 3600,
        "status": "OK",
        "topup_label": None,
    }
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="muse",
        timeout_sec=30,
        session_store=ACPSessionStore(tmp_path / "muse_acp.json"),
        write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]
    await gw.handle_message(
        {
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "/status"}]},
        },
        client,
    )
    updates = [m for m in sent if m.get("method") == "session/update"]
    usage = [
        u["params"]["update"]
        for u in updates
        if u["params"]["update"]["sessionUpdate"] == "usage_update"
    ]
    assert usage == [{"sessionUpdate": "usage_update", "used": 68, "size": 100}]
    text = sent[-2]["params"]["update"]["content"]["text"]
    assert "Meta Muse" in text
    assert "68% used" in text
    assert sent[-1]["result"]["stopReason"] == "end_turn"


async def test_status_command_and_available_commands_for_gemini(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.gemini_bridge import GeminiDirect

    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    router.bridges["gemini"].direct = direct
    direct._deliver = lambda prompt, thread_key=None: "OK"

    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="gemini",
        timeout_sec=30,
        session_store=ACPSessionStore(tmp_path / "gemini_acp.json"),
        write_line=writer,
    )
    await gw.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]
    await gw.handle_message(
        {"id": 2, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "Hi"}},
        client,
    )
    await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)

    cmd_updates = [
        m["params"]["update"]["availableCommands"]
        for m in sent
        if m.get("method") == "session/update"
        and m["params"]["update"]["sessionUpdate"] == "available_commands_update"
    ]
    assert cmd_updates
    names = [c["name"] for c in cmd_updates[-1]]
    assert "new" in names and "status" in names

    await gw.handle_message(
        {"id": 3, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "/new"}},
        client,
    )
    await gw.handle_message(
        {"id": 4, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "/status"}},
        client,
    )
    text = sent[-2]["params"]["update"]["content"]["text"]
    assert "Gemini" in text
    assert "Conversation: #2" in text
    assert sent[-1]["result"]["stopReason"] == "end_turn"

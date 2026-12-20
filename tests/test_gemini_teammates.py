"""Gemini Agent asks another bot from an OpenBot chat, and never answers with a bare card link."""

import asyncio
import re

import httpx
import pytest
from test_openbot import blocks, openbot, relay, server_entry, wait_for  # noqa: F401

from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.auth import AuthenticatedPrincipal, current_principal
from agentRelay.bridges.gemini_bridge import GeminiDirect, without_cards

CARD = "http://googleusercontent.com/action_card_content/0e982189-ce21-4ba8-b55e-d840b108a819"


@pytest.mark.parametrize(("text", "expected"), [
    (CARD, ""),
    (f"I asked Meta.\n{CARD}", "I asked Meta."),
    ("See https://example.com/card/1", "See https://example.com/card/1"),
])
def test_card_links_are_removed(text, expected):
    assert without_cards(text) == expected


@pytest.mark.parametrize("asks", ["now", "after approval", "never"])
async def test_gemini_reaches_a_teammate(
    app_instance, relay, openbot, tmp_path, monkeypatch, asks  # noqa: F811
):
    url, sent = openbot
    out, prompts, waiting = [], [], []
    if asks == "never":
        monkeypatch.setattr("agentRelay.bridges.gemini_bridge.APPROVAL_WAIT_SEC", 0.1)
    state = app_instance.state
    loop = asyncio.get_running_loop()
    session = tmp_path / "gemini.json"
    session.write_text("{}", encoding="utf-8")
    bridge = state.router.bridges["gemini"]
    bridge.session_path = str(session)
    bridge.bind(state.router, state.roster)

    async def ask(task, turn):
        login = current_principal.set(AuthenticatedPrincipal("gemini"))
        try:
            found = await state.mcp_bundle.mausbot_list_bots(task, turn)
            bot = found["bots"][0]["id"]
            reply = await state.mcp_bundle.mausbot_coordinate(task, turn, [bot], "37+18?")
            assert "task_submit" not in found["next_action"] + reply["next_action"]
        finally:
            current_principal.reset(login)

    def deliver(self, prompt):
        prompts.append(prompt)
        ids = (re.search(r"task_id=([\w-]+)", prompt)[1],
               re.search(r"turn_id=(\w+)", prompt)[1])
        if asks == "now":
            asyncio.run_coroutine_threadsafe(ask(*ids), loop).result(10)
        else:
            waiting.append(ids)
        return CARD

    monkeypatch.setattr(GeminiDirect, "_deliver", deliver)

    async def write(obj):
        out.append(obj)

    gateway = ACPGateway(relay, "test-secret-token", "gemini", 20,
                         ACPSessionStore(tmp_path / "s.json"), write_line=write)
    async with httpx.AsyncClient() as client:
        async def rpc(number, method, **params):
            await gateway.handle_message(
                {"jsonrpc": "2.0", "id": number, "method": method, "params": params}, client)

        await rpc(0, "initialize", clientInfo={"name": "openbot"})
        await rpc(1, "session/new", cwd="C:/x", mcpServers=[server_entry(url)])
        sid = out[-1]["result"]["sessionId"]
        await rpc(2, "session/prompt", sessionId=sid, prompt=blocks("Ask Shopper what 37+18 is"))

        if asks == "after approval":
            async def noted():
                return waiting and await state.router.wait_for_progress(waiting[0][0], 0, 0.1)

            assert "approval" in str(await wait_for(noted))
            await ask(*waiting[0])

        async def finished():
            return [m for m in out if m.get("id") == 2]

        await wait_for(finished)
    (task,) = await state.router.repository.list_tasks(agent_id="gemini", status=None)
    assert prompts[0].endswith("User message:\nAsk Shopper what 37+18 is")
    assert "chat from openbot" in prompts[0]
    if asks != "never":
        assert [m["recipientAgentIds"] for m in sent] == [["agent-1"]]
        assert task.status == "completed" and "passed on" in task.result
    else:
        assert not sent
        assert task.status == "failed" and "approval" in task.error_message


def test_sessions_are_saved_over_an_empty_file(tmp_path):
    path = tmp_path / "gemini.json"
    path.write_text("{}\n", encoding="utf-8")
    created = ACPSessionStore(path).create("gemini")
    assert ACPSessionStore(path).get(created.session_id)


async def test_an_old_mcp_session_still_works_after_a_restart(client):
    """Gemini reuses its old session ID and gives up after the 404 it used to get."""
    response = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "task_list", "arguments": {"agent_id": "gemini"}}},
        headers={"Authorization": "Bearer test-secret-token", "Mcp-Session-Id": "0" * 32,
                 "Accept": "application/json, text/event-stream",
                 "MCP-Protocol-Version": "2025-11-25"},
    )
    assert response.status_code == 200 and "result" in response.json()

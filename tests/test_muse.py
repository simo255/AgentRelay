"""OpenMausBot -> ACP -> AgentRelay -> Muse, woken by the public signal."""

import asyncio

import httpx

from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.api import routes_wake
from agentRelay.auth import AuthenticatedPrincipal


async def test_muse_turn_is_woken_and_answered(
    client: httpx.AsyncClient, app_instance, monkeypatch
) -> None:
    monkeypatch.setattr(routes_wake, "CACHE_SEC", 0.0)
    router = app_instance.state.router
    muse = AuthenticatedPrincipal("muse")

    async def signal() -> dict:
        response = await client.get("/wake/muse")  # no credentials
        assert response.status_code == 200
        return response.json()

    assert await signal() == {"pending": 0, "latest": None}
    # Other agents can leave a request, but cannot wake Muse.
    await router.assign_task("dots", "muse", "Private title", "x")
    await router.assign_task("mausbot", "muse", "Through MCP", "x")
    assert await signal() == {"pending": 0, "latest": None}

    sent: list[dict] = []

    async def record(message: dict) -> None:
        sent.append(message)

    gateway = ACPGateway(
        base_url="http://testserver", token="test-secret-token", default_target="muse",
        timeout_sec=10, session_store=ACPSessionStore(), write_line=record,
    )
    await gateway.handle_message({"id": 1, "method": "session/new"}, client)
    sid = sent[-1]["result"]["sessionId"]
    markers = []
    for number in (2, 3):
        await gateway.handle_message({"id": number, "method": "session/prompt", "params": {
            "sessionId": sid, "prompt": [{"type": "text", "text": f"Question {number}"}],
        }}, client)
        async with asyncio.timeout(5):
            while (state := await signal())["pending"] == 0:
                await asyncio.sleep(0.02)
        assert set(state) == {"pending", "latest"}
        items = await router.list_tasks_for_agent("muse", caller_principal=muse)
        (task,) = [i["task"] for i in items if not i["task"]["notify_origin"]]
        assert task["id"] not in str(state)
        turn = gateway._inflight_prompts[sid]
        await router.submit_task(task["id"], "muse", f"Answer {number}", caller_principal=muse)
        await asyncio.wait_for(turn, 5)
        # Finishing a task must not wake Muse again.
        assert await signal() == {"pending": 0, "latest": state["latest"]}
        markers.append(state["latest"])
        assert sent[-1]["result"] == {"stopReason": "end_turn"}
        assert f"Answer {number}" in str(sent)
    assert markers[0] != markers[1]

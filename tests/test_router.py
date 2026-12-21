"""Tests for AgentRouter, EventBus, REST API, and dashboard."""

from unittest.mock import AsyncMock

import httpx
import pytest

from agentRelay.auth import AuthenticatedPrincipal
from agentRelay.core.schemas import TaskRead


async def test_router_task_completion_notifies_origin_bridge(app_instance) -> None:
    router = app_instance.state.router
    mausbot_bridge = app_instance.state.bridges["mausbot"]
    mausbot_bridge.notify_task_completed = AsyncMock(return_value=None)

    task, _ = await router.assign_task(
        from_agent="mausbot",
        to_agent="dots",
        title="Summarize logs",
        instructions="Summarize last 10 events",
        wake_target=True,
    )
    completed = await router.submit_task(
        task_id=task.id,
        agent_id="dots",
        result="All systems nominal",
        status="completed",
    )
    assert isinstance(completed, TaskRead)
    assert completed.status == "completed"
    mausbot_bridge.notify_task_completed.assert_awaited_once()
    notified_task = mausbot_bridge.notify_task_completed.call_args.args[0]
    assert notified_task.id == task.id


async def test_rest_api_and_ui_smoke(client: httpx.AsyncClient) -> None:
    headers = {"Authorization": "Bearer test-secret-token"}

    health = await client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    # REST API requires Bearer auth
    unauth_tasks = await client.get("/api/tasks")
    assert unauth_tasks.status_code == 401

    created = await client.post(
        "/api/tasks",
        headers=headers,
        json={
            "from_agent": "mausbot",
            "to_agent": "duet",
            "title": "API task",
            "instructions": "Verify REST endpoint",
        },
    )
    assert created.status_code == 201
    task_id = created.json()["task"]["id"]

    submitted = await client.post(
        f"/api/tasks/{task_id}/submit",
        headers=headers,
        json={"agent_id": "duet", "result": "Verified", "status": "completed"},
    )
    assert submitted.status_code == 200
    assert submitted.json()["status"] == "completed"

    # The dashboard requires auth (401 unauth, 200 with Basic Auth)
    assert (await client.get("/ui")).status_code == 401
    ui = await client.get("/ui", auth=("test-ui-user", "test-admin-password"))
    assert ui.status_code == 200
    assert "AgentRelay" in ui.text
    assert "API task" in ui.text


async def test_router_normalizes_agent_aliases(app_instance) -> None:
    router = app_instance.state.router

    task, _ = await router.assign_task(
        from_agent="openmausbot",
        to_agent="claude",
        title="Alias task",
        instructions="Check normalization",
        wake_target=False,
    )
    assert task.from_agent == "mausbot"
    assert task.to_agent == "duet"

    # Dispatched tasks must be returned by default status='pending'
    await router.repository.update_task_status(task.id, status="dispatched")
    pending = await router.list_tasks_for_agent(agent_id="duet")
    assert len(pending) == 1
    assert pending[0]["task"]["id"] == task.id


async def test_pull_agents_wait_in_their_inbox(app_instance) -> None:
    router = app_instance.state.router
    for agent in ("duet", "gemini", "grok", "muse"):
        task, result = await router.assign_task(
            from_agent="mausbot", to_agent=agent, title="Hi", instructions="Answer"
        )
        assert result.delivery_method == "mcp_inbox" and task.status == "queued"
        (item,) = await router.list_tasks_for_agent(agent_id=agent)
        assert item["task"]["id"] == task.id


async def test_sender_reads_only_the_replies_to_its_own_requests(app_instance) -> None:
    router = app_instance.state.router
    muse = AuthenticatedPrincipal("muse")
    task, _ = await router.assign_task("muse", "mausbot", "Hi", "Say OK", caller_principal=muse)
    await router.assign_task("dots", "mausbot", "Private", "x")
    await router.submit_task(task.id, "mausbot", "OK")
    (item,) = await router.list_tasks_for_agent("muse", "sent", caller_principal=muse)
    assert item["task"]["id"] == task.id and item["task"]["result"] == "OK"
    with pytest.raises(PermissionError):
        await router.list_tasks_for_agent("dots", "sent", caller_principal=muse)

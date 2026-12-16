"""An agent can say what it is doing while a chat waits for it."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import update

from agentRelay.acp import ACPGateway, ACPSessionStore
from agentRelay.core.router import MAX_PROGRESS_NOTES
from agentRelay.db.models import EventLog, Task

DOTS = {"Authorization": "Bearer dots-only-token"}
DUET = {"Authorization": "Bearer duet-only-token"}


async def _task(app, agent: str = "dots") -> str:
    task, _ = await app.state.router.assign_task(
        "mausbot", agent, "t", "i", wake_target=False, notify_origin=False
    )
    return task.id


async def test_note_reaches_the_chat(client, app_instance, tmp_path, monkeypatch):
    monkeypatch.setattr("agentRelay.acp.gateway.PROGRESS_DELAY", 0.01)
    monkeypatch.setattr("agentRelay.acp.gateway.PROGRESS_POLL_SEC", 0.01)
    bundle = app_instance.state.mcp_bundle
    titles, seen = [], asyncio.Event()

    async def write(message):
        update_ = message.get("params", {}).get("update", {})
        if "title" in update_:
            titles.append(update_["title"])
            seen.set()

    async def next_title() -> str:
        await asyncio.wait_for(seen.wait(), 3)
        seen.clear()
        return titles[-1]

    gateway = ACPGateway("http://testserver", "test-secret-token", write_line=write,
                         session_store=ACPSessionStore(tmp_path / "s.json"))
    sid = gateway.store.create(target_agent="dots").session_id
    await gateway.handle_message({"id": 1, "method": "session/prompt",
                                  "params": {"sessionId": sid, "prompt": "Compare"}}, client)
    worker = gateway._inflight_prompts[sid]
    assert (await next_title()).startswith("Waiting for dots | ")
    task_id = (await bundle.task_list(agent_id="dots"))[0]["task"]["id"]
    for note in ("Je cherche les prix", "J'attends ton accord"):
        result = await bundle.task_progress(task_id=task_id, agent_id="dots", note=note)
        assert result["shown"] is True
        assert (await next_title()).startswith(f"dots: {note} | ")
    await bundle.task_submit(task_id=task_id, agent_id="dots", result="42")
    await asyncio.wait_for(worker, 3)
    # Unchanged notes are not sent again at every check.
    assert len(titles) == 4 and titles[-1] == "Reply received"


async def test_notes_are_private_short_and_limited(client, app_instance):
    bundle, repo = app_instance.state.mcp_bundle, app_instance.state.repository
    task_id = await _task(app_instance)
    url = f"/api/tasks/{task_id}/progress"
    assert (await client.get(url, headers=DOTS)).json() == {"note": None}
    with pytest.raises(ToolError, match="not found"):
        await bundle.task_progress(task_id=task_id, agent_id="duet", note="x")
    with pytest.raises(ToolError, match="empty"):
        await bundle.task_progress(task_id=task_id, agent_id="dots", note=" \n ")

    await bundle.task_progress(task_id=task_id, agent_id="dots", note="a\nb " + "c" * 500)
    note = (await client.get(url, headers=DOTS)).json()["note"]
    assert note.startswith("a b ccc") and len(note) == 160
    assert (await client.get(url, headers=DUET)).status_code == 404

    for n in range(MAX_PROGRESS_NOTES + 5):
        last = await bundle.task_progress(task_id=task_id, agent_id="dots", note=f"step {n}")
    assert last["shown"] is False
    assert len(await repo.progress_notes(task_id)) == MAX_PROGRESS_NOTES


async def test_no_progress_on_a_closed_task(app_instance):
    task_id = await _task(app_instance)
    await app_instance.state.router.cancel_task(task_id)
    result = await app_instance.state.mcp_bundle.task_progress(
        task_id=task_id, agent_id="dots", note="Still working")
    assert result["shown"] is False
    assert await app_instance.state.repository.progress_notes(task_id) == []


@pytest.mark.parametrize("quiet_sec, stuck", [(10, False), (200, True)])
async def test_dashboard_shows_the_note(client, app_instance, quiet_sec, stuck):
    state = app_instance.state
    task_id = await _task(app_instance, "muse")
    await state.mcp_bundle.task_progress(task_id=task_id, agent_id="muse", note="Reading <b>")
    now = datetime.now(UTC)
    async with state.session_factory() as session:
        await session.execute(update(Task).values(created_at=now - timedelta(seconds=900)))
        await session.execute(update(EventLog).where(EventLog.event_type == "task_progress").values(
            created_at=now - timedelta(seconds=quiet_sec)))
        await session.commit()
    page = await client.get(f"/ui/partials/exchange/{task_id}",
                            auth=("test-ui-user", "test-admin-password"))
    assert "<p>Reading &lt;b&gt;</p>" in page.text
    assert ("has not replied" in page.text) is stuck

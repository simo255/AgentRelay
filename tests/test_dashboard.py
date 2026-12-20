"""Dashboard views use real task data and explain every problem they report."""

import runpy
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import update

from agentRelay.db.models import Agent, Task
from agentRelay.ui.problems import PROBLEMS
from agentRelay.ui.setup_guide import BOT_GUIDE


@pytest.fixture
def panel(client, test_settings):
    async def get(path: str = "exchanges") -> str:
        response = await client.get(
            "/ui/partials/" + path,
            auth=(test_settings.ui_username, test_settings.hub_oauth_admin_password),
        )
        assert response.status_code == 200
        return response.text

    return get


async def test_exchanges_list_and_unused_agents(panel, app_instance):
    state = app_instance.state
    async with state.session_factory() as session:
        session.add(Agent(id="sample", display_name="Sample agent", connection_mode="inbox"))
        await session.commit()
    assert "Sample agent" not in await panel()
    await state.repository.create_task("sample", "duet", "Outgoing example", "Example")
    await state.repository.create_task("duet", "dots", "Other traffic", "Example")
    html = await panel()
    assert 'data-agent="sample"' in html and 'data-agents="sample duet"' in html
    assert 'data-active="2"' in html
    assert 'data-agent="gemini"' not in html


@pytest.mark.parametrize(
    "target, status, error, seconds, problem",
    [
        ("duet", "dispatched", None, 121, "not_read"),
        ("duet", "in_progress", None, 121, "no_reply"),
        ("mausbot", "dispatched", None, 121, "mausbot_reply"),
        ("dots", "failed", "Cancelled by ACP client", 900, "timeout"),
        ("muse", "failed", "Cancelled by ACP client", 1800, "timeout"),
        ("dots", "failed", "Cancelled by ACP client", 20, None),
        ("dots", "failed", "HTTP 401", 5, "auth"),
        ("dots", "failed", "It broke", 5, "failed"),
        ("dots", "in_progress", None, 5, None),
    ],
)
async def test_exchange_explains_its_problem(
    panel, app_instance, target, status, error, seconds, problem
):
    state = app_instance.state
    task = await state.repository.create_task("muse", target, "<b>Title</b>", "<script>x</script>")
    now = datetime.now(UTC)
    async with state.session_factory() as session:
        await session.execute(update(Task).where(Task.id == task.id).values(
            status=status, error_message=error,
            created_at=now - timedelta(seconds=seconds), updated_at=now,
        ))
        await session.commit()
    html = await panel("exchange/" + task.id)
    assert "<script>x" not in html and "<b>Title" not in html
    shown = [key for key, item in PROBLEMS.items() if f"<h3>{item.title}</h3>" in html]
    assert shown == ([problem] if problem else [])
    if not problem and status == "failed":
        assert "Nothing to fix" in html


async def test_exchange_names_consulted_bots(panel, app_instance):
    repo = app_instance.state.repository
    task = await repo.create_task("mausbot", "muse", "Ask", "Ask Shopper")
    await repo.log_event("bots_asked", "muse", payload_json={
        "task_id": task.id, "bots": [{"name": "Shopper", "assignment_id": "a"}]})
    assert "asked Shopper" in await panel("exchange/" + task.id)


async def test_dashboard_shows_cached_muse_quota(panel, app_instance):
    state = app_instance.state
    await state.repository.create_task("mausbot", "muse", "Hello", "Hi")
    state.bridges["muse"].quota = {
        "percent": 82, "plan": "Muse Free", "reset": time.time() + 7200,
        "status": "SUFFICIENT", "topup": None, "topup_label": None,
    }
    html = await panel()
    assert "82% used" in html and "Muse Free" in html
    assert "Muse has used most of its quota" in html


async def test_muse_watch_status(panel, client, app_instance):
    app_instance.state.settings.muse_bot_id = "bot"
    app_instance.state.started_at = time.monotonic() - 500
    await app_instance.state.repository.touch_agent("muse")
    assert "Muse is not watching" in await panel()
    assert (await client.get("/wake/muse")).status_code == 200
    assert "Muse is not watching" not in await panel()


async def test_setup_shows_the_address_in_use(client):
    response = await client.get(
        "/ui",
        auth=("test-ui-user", "test-admin-password"),
        headers={"X-Forwarded-Host": "other.example.com", "X-Forwarded-Proto": "https"},
    )
    assert "https://other.example.com/mcp" in response.text
    assert "https://other.example.com/wake/muse" in response.text
    assert f'href="{BOT_GUIDE}"' in response.text
    assert (Path(__file__).parents[1] / BOT_GUIDE.split("/blob/main/")[1]).is_file()


async def test_missing_exchange(client):
    response = await client.get("/ui/partials/exchange/none", auth=("test-ui-user",
                                                                  "test-admin-password"))
    assert response.status_code == 404


@pytest.mark.parametrize("site, status", [("cross-site", 403), ("same-origin", 200)])
async def test_dispatch_refuses_other_sites(client, site, status):
    response = await client.post(
        "/ui/dispatch",
        auth=("test-ui-user", "test-admin-password"),
        headers={"Sec-Fetch-Site": site},
        data={"from_agent": "mausbot", "to_agent": "duet", "title": "T", "instructions": "I"},
    )
    assert response.status_code == status


def test_generated_docs_are_current():
    docs = Path(__file__).parents[1] / "docs"
    for name, build in runpy.run_path(str(docs / "generate.py"))["PAGES"].items():
        assert (docs / name).read_text(encoding="utf-8") == build(), "Run python docs/generate.py"

"""Dashboard views use real task data and explain every problem they report."""

import runpy
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update

from agentRelay.bridges.gemini_bridge import BACKGROUND_REFUSED, SIGNED_OUT, GeminiDirect
from agentRelay.core.router import DOTS_BACKGROUND, STOPPED
from agentRelay.db.models import Agent, Task
from agentRelay.ui.monitor import NEVER_SENT
from agentRelay.ui.problems import PROBLEMS
from agentRelay.ui.setup_guide import BOT_GUIDE

MESSAGE = {"title": "T", "instructions": "I"}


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


@pytest.mark.parametrize("agent, reason", [
    ("gemini", BACKGROUND_REFUSED), ("dots", DOTS_BACKGROUND)])
async def test_refused_background_job_is_not_a_problem(panel, app_instance, agent, reason):
    repo = app_instance.state.repository
    task = await repo.create_task("mausbot", agent, "Job", "Job")
    await app_instance.state.router.cancel_task(task.id, reason)
    html = await panel("exchange/" + task.id)
    assert reason in html and 'class="problem"' not in html


async def test_jobs_never_sent_are_left_out_of_the_list(panel, app_instance):
    router, repo = app_instance.state.router, app_instance.state.repository
    await repo.create_task("mausbot", "gemini", "Real message", "Hi")
    failed = await repo.create_task("mausbot", "gemini", "Message not delivered", "Hi")
    await router.cancel_task(failed.id, SIGNED_OUT)
    # More than the list holds: they must not push real messages out of it.
    for number in range(102):
        job = await repo.create_task("mausbot", "gemini", "Hidden job", "Job")
        await router.cancel_task(job.id, NEVER_SENT[number % len(NEVER_SENT)])
    html = await panel()
    assert "Hidden job" not in html
    assert "Real message" in html and "Message not delivered" in html


async def test_message_waiting_for_an_earlier_one_is_not_a_problem(panel, app_instance, tmp_path):
    state = app_instance.state
    direct = state.router.gemini_direct = GeminiDirect(state.router, str(tmp_path / "s.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    state.router.bridges["gemini"].direct = direct
    await direct.slot.acquire()
    task, _ = await state.router.assign_task("mausbot", "gemini", "Hi", "Hello")
    async with state.session_factory() as session:
        await session.execute(update(Task).where(Task.id == task.id).values(
            created_at=datetime.now(UTC) - timedelta(minutes=5)))
        await session.commit()
    html = await panel("exchange/" + task.id)
    assert "Next in line" in html and 'class="problem"' not in html


async def test_exchange_shows_the_next_wake_up_try(panel, app_instance):
    repo = app_instance.state.repository
    task = await repo.create_task("mausbot", "dots", "Hi", "Hello")
    await repo.add_delivery(task.id, "wake", datetime.now(UTC) + timedelta(minutes=2))
    assert "Next wake-up try" in await panel("exchange/" + task.id)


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


async def test_setup_shows_the_address_in_use(client, app_instance):
    app_instance.state.settings.trusted_proxies = "127.0.0.1"
    app_instance.state.settings.allowed_hosts = "other.example.com"
    response = await client.get(
        "/ui",
        auth=("test-ui-user", "test-admin-password"),
        headers={"X-Forwarded-Host": "other.example.com", "X-Forwarded-Proto": "https"},
    )
    assert "https://other.example.com/mcp" in response.text
    assert "https://other.example.com/wake/muse" in response.text
    assert f'href="{BOT_GUIDE}"' in response.text
    assert (Path(__file__).parents[1] / BOT_GUIDE.split("/blob/main/")[1]).is_file()


async def _post(client, path, **kwargs):
    kwargs.setdefault("headers", {"Sec-Fetch-Site": "same-origin"})
    return await client.post("/ui/" + path, auth=("test-ui-user", "test-admin-password"), **kwargs)


async def test_stop_closes_an_open_message(client, panel, app_instance):
    router = app_instance.state.router
    task, _ = await router.assign_task("mausbot", "dots", "Hi", "Hello", notify_origin=False)
    assert "data-stop=" in await panel("exchange/" + task.id)
    assert (await _post(client, "again/" + task.id, data=MESSAGE)).status_code == 409
    assert (await _post(client, "stop/" + task.id)).status_code == 200
    # Even after the time a chat waits, a message that the user stopped is not a problem.
    async with app_instance.state.session_factory() as session:
        await session.execute(update(Task).where(Task.id == task.id).values(
            created_at=datetime.now(UTC) - timedelta(hours=1)))
        await session.commit()
    html = await panel("exchange/" + task.id)
    assert STOPPED in html and 'class="problem"' not in html and "data-again=" in html
    with pytest.raises(ValueError, match="already finalized"):
        await router.submit_task(task.id, "dots", "Too late")


@pytest.mark.parametrize("refs", [["muse_ws"], []])
async def test_send_again_takes_the_first_route(client, app_instance, refs):
    """A chat message keeps its app. Only a private one may enter Muse's private chat."""
    state = app_instance.state
    started = []
    state.router.muse_direct = SimpleNamespace(
        start=started.append, jobs={}, sent=set(), close=AsyncMock())
    first = await state.repository.create_task(
        "mausbot", "muse", "Hi", "Hello", notify_origin=False, app="openbot",
        muse_direct=bool(refs))
    await state.router.repository.transition_task_status(first.id, {"queued"}, "completed", "Yes")
    sent = await _post(client, "again/" + first.id, data=MESSAGE)
    copy = await state.repository.get_task(sent.json()["id"])
    assert (copy.app, copy.notify_origin, copy.title) == ("openbot", False, "T")
    assert copy.context_refs == refs and len(started) == len(refs)
    assert (await state.repository.get_agent("mausbot")).last_seen_at is None


@pytest.mark.parametrize("path", ["stop/none", "again/none"])
async def test_stop_and_send_again_are_protected(client, path):
    assert (await client.post("/ui/" + path, data=MESSAGE)).status_code == 401
    assert (await _post(client, path, data=MESSAGE)).status_code == 404
    other = await _post(client, path, data=MESSAGE, headers={"Sec-Fetch-Site": "cross-site"})
    assert other.status_code == 403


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


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({}, 403),
        ({"Sec-Fetch-Site": "same-site"}, 403),
        ({"Sec-Fetch-Site": "none"}, 403),
        ({"Sec-Fetch-Site": ""}, 403),
        ({"Sec-Fetch-Site": "cross-site", "Origin": "http://testserver"}, 403),
        ({"Origin": "https://other.example.invalid"}, 403),
        ({"Origin": "null"}, 403),
        ({"Origin": "https://other.example.invalid", "Referer": "http://testserver/ui"}, 403),
        ({"Origin": "http://testserver/evil"}, 403),
        ({"Referer": "https://other.example.invalid/page"}, 403),
        ({"Referer": "not-a-url"}, 403),
        ({"Origin": "http://testserver"}, 200),
        ({"Origin": "http://testserver:80"}, 200),
        ({"Referer": "http://testserver/ui#x/1"}, 200),
        (
            {
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "relay.example.com",
                "Origin": "https://relay.example.com",
            },
            403,  # Forwarded headers require an explicitly trusted proxy.
        ),
        (
            {
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "relay.example.com",
                "Origin": "http://relay.example.com",
            },
            403,
        ),
    ],
)
async def test_ui_csrf_fail_closed_headers(client, headers, expected):
    response = await client.post(
        "/ui/dispatch",
        auth=("test-ui-user", "test-admin-password"),
        headers=headers,
        data={"from_agent": "mausbot", "to_agent": "duet", "title": "T", "instructions": "I"},
    )
    assert response.status_code == expected


async def test_ui_csrf_blocks_cross_origin_across_all_mutation_routes(client, app_instance):
    auth = ("test-ui-user", "test-admin-password")
    task, _ = await app_instance.state.router.assign_task(
        "mausbot", "duet", "Baseline", "Hello", notify_origin=False
    )
    bad_headers = {"Origin": "https://other.example.invalid"}
    good_headers = {"Origin": "http://testserver"}

    # Cross-origin without Sec-Fetch-Site must be rejected on all three endpoints.
    r_dispatch = await client.post(
        "/ui/dispatch",
        auth=auth,
        headers=bad_headers,
        data={
            "from_agent": "mausbot",
            "to_agent": "duet",
            "title": "csrf-dispatch-check",
            "instructions": "inert-test",
        },
    )
    assert r_dispatch.status_code == 403
    r_stop = await client.post(f"/ui/stop/{task.id}", auth=auth, headers=bad_headers)
    assert r_stop.status_code == 403
    r_again = await client.post(
        f"/ui/again/{task.id}",
        auth=auth,
        headers=bad_headers,
        data={"title": "csrf-again-check", "instructions": "inert-test"},
    )
    assert r_again.status_code == 403

    # Missing all origin headers with Basic auth must also be rejected.
    assert (await client.post(f"/ui/stop/{task.id}", auth=auth)).status_code == 403
    assert (
        await client.post(f"/ui/again/{task.id}", auth=auth, data=MESSAGE)
    ).status_code == 403

    # Same-origin Origin header without Sec-Fetch-Site succeeds on all three endpoints.
    ok_dispatch = await client.post(
        "/ui/dispatch",
        auth=auth,
        headers=good_headers,
        data={"from_agent": "mausbot", "to_agent": "duet", "title": "T", "instructions": "I"},
    )
    assert ok_dispatch.status_code == 200
    ok_stop = await client.post(f"/ui/stop/{task.id}", auth=auth, headers=good_headers)
    assert ok_stop.status_code == 200
    ok_again = await client.post(
        f"/ui/again/{task.id}", auth=auth, headers=good_headers, data=MESSAGE
    )
    assert ok_again.status_code == 200


async def test_ui_csrf_allows_non_browser_admin_bearer(client):
    admin_headers = {"Authorization": "Bearer test-secret-token"}
    data = {"from_agent": "mausbot", "to_agent": "duet", "title": "T", "instructions": "I"}
    assert (await client.post("/ui/dispatch", headers=admin_headers, data=data)).status_code == 200
    cross = await client.post(
        "/ui/dispatch",
        headers={**admin_headers, "Sec-Fetch-Site": "cross-site"},
        data=data,
    )
    assert cross.status_code == 403


def test_generated_docs_are_current():
    docs = Path(__file__).parents[1] / "docs"
    for name, build in runpy.run_path(str(docs / "generate.py"))["PAGES"].items():
        assert (docs / name).read_text(encoding="utf-8") == build(), "Run python docs/generate.py"


async def test_exchanges_omits_instructions_and_result_from_data_text(panel, app_instance):
    repo = app_instance.state.repository
    task = await repo.create_task(
        "mausbot",
        "dots",
        "Release Plan",
        "UNIQUE_INSTRUCTION_SECRET_BLOB " * 20,
    )
    await repo.transition_task_status(
        task.id, {"queued"}, "completed", result="UNIQUE_RESULT_SECRET_BLOB " * 20
    )

    html = await panel()
    assert "unique_instruction_secret_blob" not in html.lower()
    assert "unique_result_secret_blob" not in html.lower()
    assert 'data-text="release plan openmausbot openai dots"' in html

    # Detail partial still returns full instructions and result.
    detail_html = await panel("exchange/" + task.id)
    assert "UNIQUE_INSTRUCTION_SECRET_BLOB" in detail_html
    assert "UNIQUE_RESULT_SECRET_BLOB" in detail_html


async def test_exchanges_search_matches_instructions_result_and_participants(panel, app_instance):
    repo = app_instance.state.repository
    t1 = await repo.create_task(
        "mausbot", "dots", "Alpha subject", "Please verify quantum_pineapple_token"
    )
    await repo.transition_task_status(
        t1.id, {"queued"}, "completed", result="All checks passed for nebula_kiwi_result"
    )
    t2 = await repo.create_task(
        "mausbot", "muse", "Beta subject", "Ordinary instructions with 100%_literal"
    )
    await repo.transition_task_status(t2.id, {"queued"}, "completed", result="Ordinary reply")

    # Matches inside instructions even though instructions are absent from data-text.
    by_instr = await panel("exchanges?q=quantum_pineapple_token")
    assert "Alpha subject" in by_instr
    assert "Beta subject" not in by_instr
    assert "quantum_pineapple_token" not in by_instr

    # Matches inside result even though result is absent from data-text.
    by_result = await panel("exchanges?q=nebula_kiwi_result")
    assert "Alpha subject" in by_result
    assert "Beta subject" not in by_result
    assert "nebula_kiwi_result" not in by_result

    # Matches participant display name.
    by_agent = await panel("exchanges?q=Meta+Muse")
    assert "Beta subject" in by_agent
    assert "Alpha subject" not in by_agent

    # LIKE wildcards are escaped cleanly.
    by_literal = await panel("exchanges?q=100%25_literal")
    assert "Beta subject" in by_literal
    assert "Alpha subject" not in by_literal

    # Unmatched query returns empty list without onboarding empty state.
    unmatched = await panel("exchanges?q=definitely_not_found_xyz")
    assert "Alpha subject" not in unmatched
    assert "No exchanges yet" not in unmatched


async def test_exchanges_etag_and_304_conditional_caching(client, test_settings, app_instance):
    auth = (test_settings.ui_username, test_settings.hub_oauth_admin_password)
    state = app_instance.state
    repo = state.repository

    t1 = await repo.create_task("mausbot", "dots", "Initial task", "Body text")
    await repo.transition_task_status(t1.id, {"queued"}, "completed", result="Done")

    first = await client.get("/ui/partials/exchanges", auth=auth)
    assert first.status_code == 200
    etag1 = first.headers.get("etag")
    assert etag1
    assert first.headers.get("cache-control") == "no-cache"

    # Second identical request returns 304 with empty body.
    second = await client.get(
        "/ui/partials/exchanges", auth=auth, headers={"If-None-Match": etag1}
    )
    assert second.status_code == 304
    assert second.content == b""
    assert second.headers.get("etag") == etag1

    # Weak ETag and comma-separated list also match.
    weak = await client.get(
        "/ui/partials/exchanges", auth=auth, headers={"If-None-Match": f'"other", W/{etag1}'}
    )
    assert weak.status_code == 304

    # Search query change produces a different ETag and 200.
    searched = await client.get(
        "/ui/partials/exchanges?q=Initial", auth=auth, headers={"If-None-Match": etag1}
    )
    assert searched.status_code == 200
    assert searched.headers.get("etag") != etag1

    # Task mutation invalidates ETag.
    t2 = await repo.create_task("mausbot", "muse", "Active task", "Working on it")
    after_task = await client.get(
        "/ui/partials/exchanges", auth=auth, headers={"If-None-Match": etag1}
    )
    assert after_task.status_code == 200
    etag2 = after_task.headers["etag"]
    assert etag2 != etag1

    # Event mutation on active task (mcp_listed changes state from queued -> read) invalidates ETag.
    await repo.log_event("mcp_listed", "muse", payload_json={"ids": [t2.id]})
    after_event = await client.get(
        "/ui/partials/exchanges", auth=auth, headers={"If-None-Match": etag2}
    )
    assert after_event.status_code == 200
    etag3 = after_event.headers["etag"]
    assert etag3 != etag2

    # Muse quota update invalidates ETag.
    state.bridges["muse"].quota = {
        "percent": 85, "plan": "Muse Pro", "reset": time.time() + 7200,
        "status": "SUFFICIENT", "topup": None, "topup_label": None,
    }
    after_quota = await client.get(
        "/ui/partials/exchanges", auth=auth, headers={"If-None-Match": etag3}
    )
    assert after_quota.status_code == 200
    etag4 = after_quota.headers["etag"]
    assert etag4 != etag3

    # Active task crossing SLOW_SEC invalidates ETag.
    async with state.session_factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == t2.id)
            .values(created_at=datetime.now(UTC) - timedelta(seconds=130))
        )
        await session.commit()
    after_slow = await client.get(
        "/ui/partials/exchanges", auth=auth, headers={"If-None-Match": etag4}
    )
    assert after_slow.status_code == 200
    assert after_slow.headers["etag"] != etag4


async def test_follow_up_computed_in_sql_and_scoped_active_events(panel, app_instance):
    repo = app_instance.state.repository
    follow = await repo.create_task(
        "mausbot", "dots", "Internal title", "Please report on assignment #42"
    )
    await repo.transition_task_status(follow.id, {"queued"}, "completed", result="Ok")

    active = await repo.create_task("mausbot", "duet", "Active work", "Do thing")
    await repo.log_event("task_created", "mausbot", "duet", payload_json={"task_id": active.id})
    await repo.log_event(
        "agent_woken", "hub", "duet", payload_json={"task_id": active.id, "delivered": True}
    )
    await repo.log_event("mcp_listed", "duet", payload_json={"ids": [active.id]})
    await repo.log_event(
        "task_progress", "duet", "mausbot", payload_json={"task_id": active.id, "note": "Step 1"}
    )
    await repo.log_event(
        "agent_woken", "hub", "dots", payload_json={"task_id": follow.id, "delivered": True}
    )

    events = await repo.list_active_task_events([active.id])
    assert [e.event_type for e in events] == ["agent_woken", "mcp_listed", "task_progress"]
    assert await repo.list_active_task_events([]) == []

    html = await panel()
    assert "Result from other bots" in html
    assert "Internal title" not in html


async def test_exchange_shows_gemini_model_in_technical_details(panel, app_instance):
    repo = app_instance.state.repository
    task = await repo.create_task("mausbot", "gemini", "Model test", "Hi")
    await repo.transition_task_status(task.id, {"queued"}, "completed", result="Just the reply")
    await repo.log_event(
        "gemini_model",
        "gemini",
        "mausbot",
        payload_json={
            "task_id": task.id,
            "requested_effort": "medium",
            "model": "4 Neon",
            "resolved_mode_category": "MODE_CATEGORY_PRO",
            "thinking_level": "THINKING_LEVEL_EXTENDED",
        },
    )

    html = await panel(f"exchange/{task.id}")
    assert "<dt>Model</dt>" in html
    assert "4 Neon · MODE_CATEGORY_PRO · THINKING_LEVEL_EXTENDED (effort: medium)" in html
    assert "gemini_model" in html
    assert "<pre>Just the reply</pre>" in html

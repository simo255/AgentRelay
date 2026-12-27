"""Turn tasks and events into exchanges, agent states and explained problems."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from agentRelay import __version__
from agentRelay.bridges import gemini_bridge, muse_direct
from agentRelay.core.agents import AGENTS, GEMINI_NOT_STOPPED
from agentRelay.core.apps import OTHER_APPS
from agentRelay.core.router import DOTS_BACKGROUND, STOPPED
from agentRelay.core.schemas import AgentRead, AgentStatus, AgentSummary
from agentRelay.mcp_server.events import is_current
from agentRelay.ui.problems import AGENT_STATES, PROBLEMS, STATES

SLOW_SEC = 120
WATCH_SEC = 120
ACTIVE_SEC = 300
EXPIRY_WARNING_SEC = 7 * 86400
FOLLOW_UPS = ("report on assignment", "downstream room requests have settled")
# Chat apps other than OpenMausBot. They are not agents: nobody can send them a message.
APPS = {app.id: app.name for app in OTHER_APPS.values()}
# Automatic jobs that AgentRelay never sent to the agent. The message list leaves them out.
NEVER_SENT = (
    DOTS_BACKGROUND,
    gemini_bridge.BACKGROUND_REFUSED,
    # Wording used before 2026-12-20, still in saved messages.
    "Background jobs are kept out of the user's Gemini discussion.",
)
# Reasons written by AgentRelay itself, and the problem each one is. None is not a problem.
REASONS = {
    GEMINI_NOT_STOPPED: None,
    STOPPED: None,
    **dict.fromkeys(NEVER_SENT),
    gemini_bridge.SIGNED_OUT: "gemini_signed_out",
    gemini_bridge.NO_ANSWER: "approval_missed",
    gemini_bridge.UNCERTAIN: "uncertain",
    muse_direct.FAILURES[muse_direct.APPROVAL]: "approval_missed",
    muse_direct.FAILURES[muse_direct.NO_CREDITS]: "muse_quota",
    muse_direct.UNCERTAIN: "uncertain",
    "Delivery uncertain after a restart": "uncertain",
}


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def failure(task: Any, total: float) -> str | None:
    if task.error_message in REASONS:
        return REASONS[task.error_message]
    reason = (task.error_message or "").lower()
    if "timeout" in reason or "timed out" in reason:
        return "timeout"
    if "cancel" in reason:
        # The ACP gateway cancels the task when its own deadline passes.
        return "timeout" if total >= AGENTS[task.to_agent].chat_timeout_sec - 2 else None
    if any(word in reason for word in ("401", "403", "unauthorized", "forbidden")):
        return "auth"
    return "failed"


def task_events(task_id: str, events: list) -> list:
    """Events of one task, oldest first."""
    matched = []
    ordered = True
    prev_id = None
    for e in events:
        data = e.payload_json
        if data.get("task_id") == task_id or task_id in data.get("ids", []):
            if prev_id is not None and e.id < prev_id:
                ordered = False
            prev_id = e.id
            matched.append(e)
    if not ordered:
        matched.sort(key=lambda e: e.id)
    return matched


async def delivery_steps(state: Any) -> dict[str, dict[str, Any]]:
    """What AgentRelay still plans for each open message, from the saved deliveries."""
    steps: dict[str, dict[str, Any]] = {}
    for row in await state.repository.deliveries():
        step = steps.setdefault(row.task_id, {})
        if row.kind == "worker":
            step["sent"] = bool(row.data_json.get("sent"))
        else:
            step[row.kind] = row
    gemini, muse = state.router.gemini_direct, state.router.muse_direct
    # Each worker sends one message at a time.
    for worker, busy in ((gemini, gemini and gemini.slot.locked()), (muse, muse and muse.sent)):
        for task_id in worker.jobs if busy else ():
            if task_id in steps and not steps[task_id].get("sent"):
                steps[task_id]["turn"] = True
    return steps


def next_step(step: dict[str, Any], state: Any) -> tuple[str, datetime] | None:
    """The next thing AgentRelay does by itself for a message, and when."""
    if row := step.get("wake"):
        return "Next wake-up try", utc(row.due_at)
    if row := step.get("reply"):
        last = row.attempt + 1 >= len(state.router.reply_windows)
        return "Closes without a reply" if last else "Next reminder", utc(row.due_at)
    return None


def exchange(
    task: Any, events: list, now: datetime, step: dict[str, Any] | None = None
) -> dict[str, Any]:
    step = step or {}
    start = utc(task.created_at)
    active = task.status not in {"completed", "failed"}
    end = now if active else utc(task.updated_at)
    total = max(0.0, (end - start).total_seconds())
    push = next((e for e in reversed(events) if e.event_type == "agent_woken"), None)
    listed = next((e for e in events if e.event_type == "mcp_listed"), None)
    progress = next((e for e in reversed(events) if e.event_type == "task_progress"), None)
    delivered = push if push and push.payload_json.get("delivered") else None

    problem = None
    if task.status == "completed":
        state = "answered"
    elif not active:
        problem = failure(task, total)
        state = "problem" if problem else "stopped"
    else:
        # An agent that says what it is doing is not stuck.
        quiet = (now - utc(progress.created_at)).total_seconds() if progress else total
        read = listed or progress or step.get("sent") or task.status == "in_progress"
        state = ("read" if read else "turn" if step.get("turn")
                 else "sent" if task.status == "dispatched" else "queued")
        if state == "turn":
            pass  # It waits for an earlier message, so nothing is wrong yet.
        elif push and not delivered and state != "read":
            problem = "delivery"
        elif quiet >= SLOW_SEC:
            problem = ("mausbot_reply" if task.to_agent == "mausbot"
                       else "no_reply" if state == "read" else "not_read")

    # Phases are measured between recorded events only. Unknown moments are never guessed.
    def offset(event) -> float | None:
        return max(0.0, (utc(event.created_at) - start).total_seconds()) if event else None

    read_at = offset(listed)
    if read_at is not None:
        phases = [("wake", "Until opened", min(read_at, total)),
                  ("work", "Until the reply" if not active else "Working",
                   max(0.0, total - read_at))]
    else:
        phases = [("wait", "Until the reply" if not active else "Waiting", total)]

    follow_up = (
        task.follow_up
        if hasattr(task, "follow_up")
        else any(x in task.instructions for x in FOLLOW_UPS)
    )
    model_evt = next((e for e in reversed(events) if e.event_type == "gemini_model"), None)
    model_info: str | None = None
    if model_evt is not None:
        mp = model_evt.payload_json or {}
        parts = [
            str(mp.get(k) or "").strip()
            for k in ("model", "resolved_mode_category", "thinking_level")
            if str(mp.get(k) or "").strip()
        ]
        summary = " · ".join(parts)
        req_eff = str(mp.get("requested_effort") or "").strip()
        if req_eff:
            summary = f"{summary} (effort: {req_eff})" if summary else f"effort: {req_eff}"
        model_info = summary or None
    return {
        "task": task, "source": task.sender, "active": active,
        "state": state, "problem": problem, "total": total,
        "phases": phases, "follow_up": follow_up,
        "events": events, "offset": offset,
        "model_info": model_info,
        "note": (progress.payload_json["note"] if active and progress
                 else task.error_message if state == "stopped" and task.error_message in REASONS
                 else None),
    }


def login_issue(agent_id: str, state: Any) -> tuple[str | None, float]:
    """Return the OAuth problem of an agent, if any, and when its newest login expires."""
    expiry = max((t.expires_at for t in state.auth_manager.access_tokens.values()
                  if t.agent_id == agent_id), default=0.0)
    if not expiry:
        return None, expiry
    left = expiry - time.time()
    if left <= 0:
        return "login_expired", expiry
    return ("login_expiring" if left < EXPIRY_WARNING_SEC else None), expiry


def subscription_issue(state: Any) -> str | None:
    """Return why Dots cannot be woken, if it cannot."""
    bridge = state.bridges["dots"]
    manager = bridge.event_manager
    subs = [s for s in manager.subscriptions.values()
            if s.to_agent in {"dots", "*"} and s.event_name == "task.assigned"]
    if not bridge.mcp_events_enabled:
        return "notifications_off"
    if not manager.event_webhook_url:
        if not subs:
            return "no_subscription"
        if not any(is_current(s) for s in subs):
            return "subscription_expired"
    return None


def gemini_signed_out(state: Any) -> bool:
    """Whether the direct wake-up of Gemini is set but needs a new sign-in."""
    direct = state.router.gemini_direct
    return bool(direct and direct.signed_out)


def muse_watching(state: Any) -> bool:
    """Whether Muse is awake, or can be woken."""
    polled = getattr(state, "muse_polled_at", state.started_at)
    return time.monotonic() - polled <= WATCH_SEC or state.bridges["muse"].can_wake()


def agent_status(agent: AgentRead, state: Any) -> AgentStatus:
    """Deduce what an agent can do now. Cloud agents never say whether they are running."""
    login, expiry = login_issue(agent.id, state)
    if login == "login_expired":
        return "disconnected"
    seen = agent.last_seen_at
    if seen and (datetime.now(UTC) - utc(seen)).total_seconds() < ACTIVE_SEC:
        return "active"
    if agent.id == "mausbot" and state.bridges["mausbot"].retry_wake:
        return "ready"
    if agent.id == "gemini" and state.router.gemini_direct and not gemini_signed_out(state):
        return "ready"
    if not seen and not expiry:
        return "disconnected"
    if agent.id == "dots":
        issue = subscription_issue(state)
        if issue != "notifications_off":
            return "disconnected" if issue else "ready"
    if agent.id == "muse" and muse_watching(state):
        return "ready"
    return "asleep"


def quota_issue(state: Any) -> str | None:
    """Return a Muse quota warning from the last snapshot, if usage is high."""
    quota = state.bridges["muse"].quota
    percent = quota.get("percent") if quota else None
    if state.bridges["muse"].out_of_credits or (percent is not None and percent >= 100):
        return "muse_quota"
    if percent is not None and percent >= 95:
        return "muse_quota_critical"
    if percent is not None and percent >= 80:
        return "muse_quota_high"
    return None


def quota_text(quota: dict | None) -> str | None:
    """Short dashboard line for the last Muse usage snapshot."""
    if not quota:
        return None
    parts = [f"{quota['percent']}% used"]
    if quota.get("plan"):
        parts.append(quota["plan"])
    reset = quota.get("reset")
    if isinstance(reset, (int, float)):
        left = reset / 1000 - time.time() if reset > 10**12 else reset - time.time()
        if left > 0:
            parts.append(
                f"resets in {int(left // 3600)} h" if left >= 3600
                else f"resets in {max(1, int(left // 60))} min"
            )
    if quota.get("topup_label"):
        parts.append(quota["topup_label"])
    return " · ".join(parts)


def agent_issue(agent_id: str, state: Any, has_traffic: bool) -> str | None:
    """Return the first connection problem of an agent, most blocking first."""
    login, _ = login_issue(agent_id, state)
    if login == "login_expired":
        return login
    if agent_id == "dots" and (issue := subscription_issue(state)):
        return issue
    # Muse often sleeps, which must not hide a login about to expire.
    if login:
        return login
    if agent_id == "gemini" and gemini_signed_out(state):
        return "gemini_signed_out"
    if agent_id == "muse" and state.bridges["muse"].refused:
        return "muse_wake_refused"
    if agent_id == "muse" and (issue := quota_issue(state)):
        return issue
    if agent_id == "muse" and (state.settings.muse_bot_id or has_traffic):
        if not muse_watching(state):
            return "watch_stopped"
    return None


def app_card(app_id: str, tasks: list, state: Any) -> dict[str, Any]:
    seen = next((utc(t.created_at) for t in tasks if t.app == app_id), None)
    status: AgentStatus = "ready" if getattr(
        state.alert_channels.get(app_id), "url", "") else "asleep" if seen else (
        "disconnected")
    if seen and (datetime.now(UTC) - seen).total_seconds() < ACTIVE_SEC:
        status = "active"
    agent = AgentSummary(id=app_id, display_name=APPS[app_id], connection_mode="local_hub",
                         status=status, last_seen_at=seen)
    return {"agent": agent, "issue": None, "seen": status != "disconnected", "quota": None,
            "last": seen, "typical": None, "login": None}


def typical_reply(rows: list[dict]) -> float | None:
    """Median time of the last 20 answered exchanges."""
    times = [r["total"] for r in rows if r["state"] == "answered"][:20]
    return median(times) if times else None


def server_info(state: Any) -> list[tuple[str, str]]:
    """What runs here, for the Help page."""
    cfg = state.settings
    apps = [name for key, name in {"mausbot": "OpenMausBot", **APPS}.items()
            if getattr(state.alert_channels.get(key), "url" if key in APPS else "webhook_url", "")]
    alerts = "On, sent to " + " and ".join(apps) if apps else "Off, no webhook address is set"
    days = cfg.retention_days
    return [
        ("Version", __version__),
        ("Running for", _age(time.monotonic() - state.started_at)),
        ("Alerts", alerts if cfg.alerts_enabled else "Off, ALERTS_ENABLED is false"),
        ("Messages kept", f"{days} days" if days else "Forever"),
    ]


def _age(seconds: float) -> str:
    age = timedelta(seconds=seconds)
    return f"{age.days} d {age.seconds // 3600} h" if age.days else (
        f"{age.seconds // 3600} h {age.seconds % 3600 // 60} min")


async def overview(state: Any, q: str | None = None) -> dict[str, Any]:
    repo = state.repository
    agents = (await state.router.get_hub_status()).agents
    names = {a.id: a.display_name for a in agents} | APPS
    query = (q or "").strip()
    match_agents = (
        [
            key
            for key, label in names.items()
            if query.lower() in key.lower() or query.lower() in label.lower()
        ]
        if query
        else ()
    )
    tasks = await repo.list_task_summaries(
        limit=100,
        hide_errors=NEVER_SENT,
        follow_ups=FOLLOW_UPS,
        query=query or None,
        match_agents=match_agents,
    )
    active_tasks = [t for t in tasks if t.status not in {"completed", "failed"}]
    by_task: dict[str, list] = {}
    if active_tasks:
        active_ids = {t.id for t in active_tasks}
        since = min(t.created_at for t in active_tasks) - timedelta(seconds=1)
        events = await repo.list_active_task_events(active_ids, since=since)
        for event in events:
            data = event.payload_json
            for key in ({data.get("task_id"), *data.get("ids", [])} & active_ids):
                by_task.setdefault(key, []).append(event)
    now = datetime.now(UTC)
    steps = await delivery_steps(state)
    rows = [exchange(t, by_task.get(t.id, []), now, steps.get(t.id)) for t in tasks]
    traffic = {key for t in tasks for key in (t.sender, t.to_agent)}

    cards = []
    for agent in agents:
        bridge = state.bridges.get(agent.id)
        manager = getattr(bridge, "event_manager", None)
        configured = any(getattr(bridge, key, None) for key in (
            "webhook_url", "mcp_url", "direct")) or bool(
            agent.id == "mausbot" and getattr(bridge, "retry_wake", False)) or bool(
            manager and (manager.event_webhook_url or manager.subscriptions))
        seen = agent.id in traffic or agent.last_seen_at or agent.pending_tasks or configured
        issue = agent_issue(agent.id, state, agent.id in traffic) if seen else None
        quota = quota_text(state.bridges["muse"].quota) if agent.id == "muse" else None
        replies = [r for r in rows if r["task"].to_agent == agent.id and r["state"] == "answered"]
        # Replies carried by a direct worker were once not recorded as activity.
        moments = [agent.last_seen_at, *(r["task"].updated_at for r in replies)]
        last = max((utc(m) for m in moments if m), default=None)
        expiry = login_issue(agent.id, state)[1]
        cards.append({
            "agent": agent, "issue": issue, "seen": bool(seen), "quota": quota,
            "last": last, "typical": typical_reply(replies),
            "login": datetime.fromtimestamp(expiry, UTC) if expiry else None,
        })
    cards.extend(app_card(app_id, tasks, state) for app_id in APPS)
    cards.sort(key=lambda c: not c["seen"])

    return {
        "rows": rows, "cards": cards,
        "names": names, "apps": APPS, "query": query,
        "problems": PROBLEMS, "states": STATES, "agent_states": AGENT_STATES,
        "active": sum(r["active"] for r in rows),
        "broken": sum(bool(r["problem"]) for r in rows),
        "median": typical_reply(rows),
        "sample": min(20, sum(r["state"] == "answered" for r in rows)),
    }


async def detail(state: Any, task: Any) -> dict[str, Any]:
    agents = (await state.router.get_hub_status()).agents
    events = task_events(task.id, await state.repository.events_for_window(task))
    consulted = {}
    for event in events:
        if event.event_type == "bots_asked":
            for bot in event.payload_json.get("bots", []):
                consulted[bot.get("assignment_id") or bot.get("name")] = bot
    step = (await delivery_steps(state)).get(task.id, {})
    return {
        "x": exchange(task, events, datetime.now(UTC), step),
        "next": next_step(step, state), "consulted": list(consulted.values()),
        "names": {a.id: a.display_name for a in agents} | APPS,
        "problems": PROBLEMS, "states": STATES,
    }

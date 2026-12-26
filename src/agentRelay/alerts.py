"""Tell the user in OpenMausBot or OpenBot about problems only the dashboard shows."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from agentRelay.core.agents import AGENTS
from agentRelay.ui.monitor import (
    delivery_steps,
    exchange,
    gemini_signed_out,
    login_issue,
    quota_issue,
    subscription_issue,
    utc,
)
from agentRelay.ui.problems import PROBLEMS

logger = logging.getLogger(__name__)

CHECK_EVERY_SEC = 60
# A subscription can disappear for a moment while ChatGPT renews it.
SUBSCRIPTION_GRACE_SEC = 600
REMIND_SEC = 86400
MAX_TASK_AGE = timedelta(days=1)


@dataclass(frozen=True)
class Alert:
    key: str
    problem: str
    subject: str
    task_id: str | None = None
    # Seconds before the same alert may be sent again. None means never.
    repeat_sec: int | None = None
    detail: str = ""

    def text(self) -> str:
        item = PROBLEMS[self.problem]
        steps = "\n".join(f"- {step}" for step in item.steps)
        extra = f"{self.detail}\n" if self.detail else ""
        return f"{self.subject}: {item.title}\n{extra}{item.what}\n{steps}"


class AlertMonitor:
    def __init__(self, state: Any) -> None:
        self.state = state
        self._broken_since: dict[str, float] = {}

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception:
                logger.exception("Alert check failed")
            await asyncio.sleep(CHECK_EVERY_SEC)

    async def check(self) -> None:
        """Send every new problem in one message. A failed send is tried again at the next check."""
        candidates = await self._current()
        if not candidates:
            return
        last_sent = await self.state.repository.last_alerts([a.key for a in candidates])
        now = datetime.now(UTC)
        alerts = [a for a in candidates if self._is_due(a, last_sent.get(a.key), now)]
        if alerts:
            await self._send(alerts)

    async def approval_needed(self, task: Any, detail: str = "") -> None:
        """Muse waits for the user, so do not wait for the next check."""
        alert = Alert(f"task:{task.id}:approval", "muse_approval",
                      f"Muse, message “{task.title[:80]}”", task.id,
                      detail=" ".join(detail.split())[:160])
        if await self._due(alert):
            await self._send([alert])

    async def _send(self, alerts: list[Alert]) -> None:
        text = "\n\n".join(alert.text() for alert in alerts)
        # One app is enough: a retry for the other would repeat the alert in the first.
        sent = await asyncio.gather(
            *(channel.send_alert(text) for channel in self.state.alert_channels.values()),
        )
        if not any(sent):
            return
        for alert in alerts:
            await self.state.repository.log_event(
                event_type="alert_sent",
                source_agent="hub",
                target_agent="mausbot",
                payload_json={"key": alert.key, "problem": alert.problem, "task_id": alert.task_id},
            )

    @staticmethod
    def _is_due(alert: Alert, sent: datetime | None, now: datetime) -> bool:
        if sent is None:
            return True
        return alert.repeat_sec is not None and (
            now - utc(sent)
        ) >= timedelta(seconds=alert.repeat_sec)

    async def _due(self, alert: Alert) -> bool:
        sent = await self.state.repository.last_alert(alert.key)
        return self._is_due(alert, sent, datetime.now(UTC))

    async def _current(self) -> list[Alert]:
        found = []
        agents = await self.state.repository.list_agents()
        names = {agent.id: agent.display_name for agent in agents}
        for agent in agents:
            issue, expires_at = login_issue(agent.id, self.state)
            if issue:
                # One alert a week before, one the day before and one when it has expired.
                last_day = issue == "login_expiring" and expires_at - time.time() < 86400
                key = f"{agent.id}:{issue}:{int(expires_at)}" + (":last-day" if last_day else "")
                found.append(Alert(key, issue, agent.display_name))
            if agent.id == "dots" and agent.last_seen_at:
                issue = subscription_issue(self.state)
                # Turning notifications off is a choice, not a problem.
                if issue and issue != "notifications_off":
                    since = self._broken_since.setdefault(agent.id, time.monotonic())
                    if time.monotonic() - since >= SUBSCRIPTION_GRACE_SEC:
                        found.append(Alert(
                            f"dots:{issue}", issue, agent.display_name, repeat_sec=REMIND_SEC
                        ))
                else:
                    self._broken_since.pop(agent.id, None)
            if agent.id == "muse" and self.state.bridges["muse"].refused:
                found.append(Alert("muse:muse_wake_refused", "muse_wake_refused",
                                   agent.display_name, repeat_sec=REMIND_SEC))
            if agent.id == "gemini" and gemini_signed_out(self.state):
                found.append(Alert("gemini:gemini_signed_out", "gemini_signed_out",
                                   agent.display_name, repeat_sec=REMIND_SEC))
            if agent.id == "muse" and (issue := quota_issue(self.state)):
                reset = (self.state.bridges["muse"].quota or {}).get("reset") or 0
                found.append(Alert(f"muse:{issue}:{int(reset)}", issue,
                                   agent.display_name, repeat_sec=REMIND_SEC))

        now = datetime.now(UTC)
        steps = await delivery_steps(self.state)
        aged_tasks = [
            task
            for task in await self.state.repository.list_tasks(status="pending", limit=100)
            if timedelta(seconds=AGENTS[task.to_agent].alert_after_sec)
            <= now - utc(task.created_at)
            <= MAX_TASK_AGE
        ]
        if aged_tasks:
            events_by_task = await self.state.repository.events_for_tasks(
                aged_tasks,
                event_types=("agent_woken", "mcp_listed", "task_progress"),
            )
            for task in aged_tasks:
                events = events_by_task.get(task.id, [])
                problem = exchange(task, events, now, steps.get(task.id))["problem"]
                if problem:
                    name = names.get(task.to_agent, task.to_agent)
                    subject = f"{name}, message “{task.title[:80]}”"
                    found.append(Alert(f"task:{task.id}", problem, subject, task.id))
        return found

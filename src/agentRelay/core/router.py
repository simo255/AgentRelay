"""Central orchestrator routing tasks across agent bridges."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from agentRelay.bridges.dots_bridge import DotsBridge
from agentRelay.core.clean import clean_message, clean_title
from agentRelay.core.event_bus import EventBus
from agentRelay.core.schemas import (
    AgentRead,
    AgentStatus,
    AgentSummary,
    BusEvent,
    DispatchResult,
    HubStatusRead,
    TaskRead,
)
from agentRelay.db.models import utc_now
from agentRelay.db.repository import AgentRelayRepository

if TYPE_CHECKING:
    from agentRelay.auth import AuthenticatedPrincipal
    from agentRelay.bridges.base import BaseAgentBridge

logger = logging.getLogger(__name__)

# Delays before each new attempt, about 8 minutes in total. A Dots chat waits 15.
WAKE_RETRY_DELAYS = (5.0, 30.0, 120.0, 300.0)

# Marks a request whose chat gave up waiting. Only these accept a reply after being closed.
CHAT_TIMEOUT = "Timed out: the chat stopped waiting"

# Keeps a looping agent from filling the log.
MAX_PROGRESS_NOTES = 30
MAX_NOTE_LENGTH = 160

VALID_AGENT_IDS = {"mausbot", "dots", "duet", "gemini", "muse"}

AGENT_ALIASES: dict[str, str] = {
    "mausbot": "mausbot",
    "openmausbot": "mausbot",
    "open-mausbot": "mausbot",
    "maus": "mausbot",
    "dots": "dots",
    "chatgpt": "dots",
    "openai": "dots",
    "openai_dots": "dots",
    "openai-dots": "dots",
    "gpt": "dots",
    "duet": "duet",
    "claude": "duet",
    "anthropic": "duet",
    "claude_duet": "duet",
    "claude-duet": "duet",
    "gemini": "gemini",
    "google": "gemini",
    "gemini_agent": "gemini",
    "gemini-agent": "gemini",
    "muse": "muse",
    "meta": "muse",
    "meta_muse": "muse",
    "meta-muse": "muse",
}


class TaskRevised(ValueError):
    def __init__(self, task: TaskRead):
        super().__init__("User updated this task. Read it again before submitting.")
        self.task = task


class AgentRouter:
    """Decoupled orchestrator coordinating tasks and bridges."""

    def __init__(
        self,
        repository: AgentRelayRepository,
        event_bus: EventBus,
        bridges: dict[str, BaseAgentBridge] | None = None,
    ) -> None:
        self.repository = repository
        self.event_bus = event_bus
        self.bridges: dict[str, BaseAgentBridge] = bridges or {}
        self._task_locks: dict[str, asyncio.Lock] = {}
        self.wake_retry_delays = WAKE_RETRY_DELAYS
        # Two reminders, then a final response window. Inbox polls never reset it.
        self.dots_reply_windows = (60.0, 120.0, 180.0)
        self._reply_jobs: dict[str, asyncio.Task[None]] = {}
        self._unread_retries: set[str] = set()
        self._retry_jobs: set[asyncio.Task[None]] = set()
        self.muse_direct = None
        self.gemini_direct = None
        # Set by the application, which knows the logins and wake-up signals.
        self.agent_status: Callable[[AgentRead], AgentStatus] = lambda _: "asleep"

    def _get_task_lock(self, task_id: str) -> asyncio.Lock:
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    @staticmethod
    def _enforce_caller_identity(
        agent_id: str, caller_principal: AuthenticatedPrincipal | None
    ) -> None:
        if caller_principal is None or caller_principal.is_admin:
            return
        if agent_id != caller_principal.agent_id:
            raise PermissionError(
                f"Credential bound to '{caller_principal.agent_id}' cannot act as '{agent_id}'"
            )

    async def _mark_seen(self, agent_id: str, principal: AuthenticatedPrincipal | None) -> None:
        """Record activity of the agent itself, not of someone acting in its name.

        OpenMausBot has no identity of its own: its gateway uses the admin token.
        """
        if principal and (principal.agent_id == agent_id or agent_id == "mausbot"):
            await self.repository.touch_agent(agent_id)

    def register_bridge(self, bridge: BaseAgentBridge) -> None:
        """Register or replace an agent bridge."""
        self.bridges[bridge.agent_id] = bridge

    def _normalize_agent(self, agent_id: str) -> str:
        normalized = AGENT_ALIASES.get(agent_id.strip().lower(), agent_id.strip().lower())
        if normalized not in VALID_AGENT_IDS:
            raise ValueError(
                f"Unknown agent_id '{agent_id}'. Must be one of: {sorted(VALID_AGENT_IDS)}"
            )
        return normalized

    async def _emit(
        self,
        event_type: str,
        source_agent: str,
        target_agent: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        data = payload or {}
        await self.repository.log_event(
            event_type=event_type,
            source_agent=source_agent,
            target_agent=target_agent,
            payload_json=data,
        )
        await self.event_bus.publish(
            BusEvent(
                event_type=event_type,  # type: ignore[arg-type]
                source_agent=source_agent,
                target_agent=target_agent,
                payload=data,
                created_at=utc_now(),
            )
        )

    async def assign_task(
        self,
        from_agent: str,
        to_agent: str,
        title: str,
        instructions: str,
        parent_task_id: str | None = None,
        wake_target: bool = True,
        notify_origin: bool = True,
        app: str | None = None,
        caller_principal: AuthenticatedPrincipal | None = None,
    ) -> tuple[TaskRead, DispatchResult | None]:
        """Create a task and optionally dispatch it to the target agent bridge."""
        from_agent = self._normalize_agent(from_agent)
        to_agent = self._normalize_agent(to_agent)
        self._enforce_caller_identity(from_agent, caller_principal)
        if not app:
            await self._mark_seen(from_agent, caller_principal)

        if from_agent == "mausbot" and not notify_origin:
            original, instructions = instructions, clean_message(instructions)
            title = clean_title(title, original, instructions)
        task = await self.repository.create_task(
            from_agent=from_agent,
            to_agent=to_agent,
            title=title,
            instructions=instructions,
            parent_task_id=parent_task_id,
            notify_origin=notify_origin,
            app=app,
            muse_direct=bool(
                self.muse_direct and to_agent == "muse" and from_agent == "mausbot"
                and not notify_origin and caller_principal and caller_principal.is_admin
            ),
        )
        await self._emit(
            event_type="task_created",
            source_agent=from_agent,
            target_agent=to_agent,
            payload={
                "task_id": task.id,
                "title": task.title,
                "wake_target": wake_target,
            },
        )

        dispatch_result: DispatchResult | None = None
        if wake_target:
            dispatch_result = await self.dispatch(task)
            refreshed = await self.repository.get_task(task.id)
            if refreshed is not None:
                task = refreshed
        return task, dispatch_result

    async def dispatch(self, task: TaskRead) -> DispatchResult:
        """Dispatch a task through its bridge, and retry later if the wake-up failed."""
        if task.to_agent == "muse" and task.context_refs == ["muse_ws"]:
            if self.muse_direct is not None and task.status == "queued":
                if await self.repository.claim_muse(task.id):
                    self.muse_direct.start(task)
            return DispatchResult(task_id=task.id, agent_id="muse", delivered=True,
                                  status="dispatched", delivery_method="muse_ws")
        result = await self._wake(task)
        bridge = self.bridges.get(task.to_agent)
        if (
            bridge is not None
            and bridge.retry_wake
            and not result.delivered
            and task.id not in self._unread_retries
        ):
            self._unread_retries.add(task.id)
            job = asyncio.create_task(self._retry_wake(task.id))
            self._retry_jobs.add(job)
            job.add_done_callback(self._retry_jobs.discard)
        return result

    async def _retry_wake(self, task_id: str) -> None:
        """Stop as soon as the agent is woken, reads its tasks, or the task is closed."""
        try:
            for delay in self.wake_retry_delays:
                await asyncio.sleep(delay)
                task = await self.repository.get_task(task_id)
                if task_id not in self._unread_retries or task is None or task.status != "queued":
                    return
                if (await self._wake(task)).delivered:
                    return
            logger.warning("Gave up waking the agent for task %s", task_id)
        except Exception:
            logger.exception("Wake-up retry failed for task %s", task_id)
        finally:
            self._unread_retries.discard(task_id)

    def _watch_if_pending(self, task: TaskRead, sent: int = 0) -> None:
        bridge = self.bridges.get(task.to_agent)
        if (
            isinstance(bridge, DotsBridge) and bridge.retry_wake
            and task.status in {"queued", "dispatched", "in_progress"}
            and task.id not in self._reply_jobs
        ):
            self._reply_jobs[task.id] = asyncio.create_task(
                self._watch_dots_reply(task.id, bridge, sent)
            )

    async def restore_dots_watches(self) -> None:
        """Resume previously read chats without reissuing spent reminders."""
        for task in await self.repository.list_tasks(agent_id="dots", status="pending"):
            events = await self.repository.events_for_window(task)
            if any(e.event_type == "mcp_listed" and e.source_agent == "dots"
                   and task.id in e.payload_json.get("ids", []) for e in events):
                sent = sum(e.event_type == "dots_reminder"
                           and e.payload_json.get("task_id") == task.id for e in events)
                self._watch_if_pending(task, sent)

    async def _watch_dots_reply(self, task_id: str, bridge: DotsBridge, sent: int) -> None:
        try:
            seen = 0
            windows = self.dots_reply_windows
            for index in range(min(sent, len(windows) - 1), len(windows)):
                while True:
                    notes = await self.wait_for_progress(task_id, seen, windows[index])
                    task = await self.repository.get_task(task_id)
                    if task is None or task.status in {"completed", "failed"}:
                        return
                    if len(notes) == seen:
                        break
                    # New progress restarts this window without replenishing retries.
                    seen = len(notes)
                if index == len(windows) - 1:
                    await self.cancel_task(task_id, "Dots did not respond after reminders")
                    return
                try:
                    delivered = await bridge.remind(task)
                except Exception:
                    logger.exception("Dots reminder failed for %s", task_id)
                    delivered = False
                await self.repository.log_event(
                    event_type="dots_reminder", source_agent="hub", target_agent="dots",
                    payload_json={"task_id": task_id, "attempt": index + 1, "delivered": delivered},
                )
        except Exception:
            logger.exception("Dots reply monitor failed for %s", task_id)
        finally:
            self._reply_jobs.pop(task_id, None)

    async def close(self) -> None:
        """Stop pending wake-up retries."""
        if self.muse_direct:
            await self.muse_direct.close()
        if self.gemini_direct:
            await self.gemini_direct.close()
        jobs = [*self._retry_jobs, *self._reply_jobs.values()]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def _wake(self, task: TaskRead) -> DispatchResult:
        bridge = self.bridges.get(task.to_agent)
        if bridge is None:
            return DispatchResult(
                task_id=task.id,
                agent_id=task.to_agent,
                delivered=False,
                status=task.status,
                delivery_method="unregistered_bridge",
                detail=f"No bridge registered for {task.to_agent}",
            )

        result = await bridge.wake(task)
        if result.status in {"dispatched", "in_progress"}:
            async with self._get_task_lock(task.id):
                await self.repository.transition_task_status(
                    task.id,
                    allowed_from={"queued", "dispatched"},
                    new_status=result.status,
                )

        await self._emit(
            event_type="agent_woken",
            source_agent="hub",
            target_agent=task.to_agent,
            payload={
                "task_id": task.id,
                "delivered": result.delivered,
                "delivery_method": result.delivery_method,
                "status": result.status,
            },
        )
        return result

    async def list_tasks_for_agent(
        self,
        agent_id: str,
        status: str = "pending",
        caller_principal: AuthenticatedPrincipal | None = None,
    ) -> list[dict[str, Any]]:
        """List tasks for an agent, or with status='sent' its own latest requests."""
        agent_id = self._normalize_agent(agent_id)
        self._enforce_caller_identity(agent_id, caller_principal)
        await self._mark_seen(agent_id, caller_principal)
        if status == "sent":
            tasks = await self.repository.list_tasks(from_agent=agent_id, limit=10)
        else:
            tasks = await self.repository.list_tasks(agent_id=agent_id, status=status)
            self._unread_retries.difference_update(task.id for task in tasks)
            for task in tasks:
                self._watch_if_pending(task)
        return [{"task": task.model_dump(mode="json")} for task in tasks]

    async def steer_task(self, task_id: str, text: str) -> bool:
        async with self._get_task_lock(task_id):
            return await self.repository.steer(task_id, text)

    async def report_progress(
        self,
        task_id: str,
        agent_id: str,
        note: str,
        caller_principal: AuthenticatedPrincipal | None = None,
    ) -> bool:
        """Show the sender what the agent is doing. Return False when nobody can see it."""
        agent_id = self._normalize_agent(agent_id)
        self._enforce_caller_identity(agent_id, caller_principal)
        note = " ".join(note.split())[:MAX_NOTE_LENGTH]
        if not note:
            raise ValueError("note must not be empty")
        async with self._get_task_lock(task_id):
            task = await self.repository.get_task(task_id)
            # The same answer for a task of another agent, so IDs cannot be tested.
            if task is None or task.to_agent != agent_id:
                raise ValueError(f"Task '{task_id}' not found")
            await self._mark_seen(agent_id, caller_principal)
            if task.status in {"completed", "failed"}:
                return False
            notes = await self.repository.progress_notes(task_id)
            if len(notes) >= MAX_PROGRESS_NOTES:
                return False
            if not notes or notes[-1] != note:
                await self._emit(
                    event_type="task_progress",
                    source_agent=agent_id,
                    target_agent=task.from_agent,
                    payload={"task_id": task_id, "note": note},
                )
        return True

    async def wait_for_progress(
        self, task_id: str, seen: int = 0, timeout_sec: float = 0.0
    ) -> list[str]:
        """Return the notes of a task, as soon as there are more than `seen`."""
        deadline = time.monotonic() + timeout_sec
        async with self.event_bus.subscribe() as queue:
            notes = await self.repository.progress_notes(task_id)
            while len(notes) <= seen and (remaining := deadline - time.monotonic()) > 0:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError:
                    break
                if event.payload.get("task_id") != task_id:
                    continue
                if event.event_type == "task_completed":
                    break
                notes = await self.repository.progress_notes(task_id)
        return notes

    async def submit_task(
        self,
        task_id: str,
        agent_id: str,
        result: str,
        status: str = "completed",
        error_message: str | None = None,
        caller_principal: AuthenticatedPrincipal | None = None,
    ) -> TaskRead:
        """Complete or fail a task and notify the caller."""
        agent_id = self._normalize_agent(agent_id)
        self._enforce_caller_identity(agent_id, caller_principal)
        if status not in {"completed", "failed"}:
            raise ValueError("status must be 'completed' or 'failed'")

        async with self._get_task_lock(task_id):
            existing = await self.repository.get_task(task_id)
            if existing is None:
                raise ValueError(f"Task '{task_id}' not found")
            if existing.to_agent != agent_id and (
                caller_principal is None or not caller_principal.is_admin
            ):
                raise PermissionError(
                    f"Task '{task_id}' is assigned to '{existing.to_agent}', not '{agent_id}'"
                )

            if existing.to_agent == "dots" and await self.repository.needs_reread(task_id):
                raise TaskRevised(existing)

            late = existing.status == "failed" and existing.error_message == CHAT_TIMEOUT
            allowed = {"queued", "dispatched", "in_progress"} | ({"failed"} if late else set())
            await self._mark_seen(agent_id, caller_principal)
            updated = await self.repository.transition_task_status(
                task_id=task_id,
                allowed_from=allowed,
                new_status=status,
                result=result,
                # A late reply replaces the timeout.
                error_message=error_message or "" if late else error_message,
            )
            if updated is None:
                raise ValueError(f"Task '{task_id}' is already finalized")

        await self._emit(
            event_type="task_completed",
            source_agent=agent_id,
            target_agent=updated.from_agent,
            payload={
                "task_id": updated.id,
                "status": updated.status,
                "title": updated.title,
            },
        )

        # The ACP gateway returns replies itself, except once its chat has stopped waiting.
        # The bridge belongs to OpenMausBot, so it must not get a late reply for another app.
        if (updated.notify_origin or late) and updated.from_agent != agent_id and not updated.app:
            origin_bridge = self.bridges.get(updated.from_agent)
            if origin_bridge is not None:
                try:
                    await origin_bridge.notify_task_completed(updated)
                except Exception as exc:
                    logger.exception(
                        "Failed to notify origin bridge %s on task completion",
                        updated.from_agent,
                    )
                    await self._emit(
                        event_type="sync_error",
                        source_agent="hub",
                        target_agent=updated.from_agent,
                        payload={"task_id": updated.id, "error": str(exc)},
                    )

        return updated

    async def cancel_task(
        self,
        task_id: str,
        reason: str = "Cancelled by ACP client",
    ) -> TaskRead | None:
        """Cancel an active task without triggering origin webhooks."""
        async with self._get_task_lock(task_id):
            existing = await self.repository.get_task(task_id)
            if existing is None:
                return None
            if existing.status in {"completed", "failed"}:
                return existing
            updated = await self.repository.transition_task_status(
                task_id=task_id,
                allowed_from={"queued", "dispatched", "in_progress"},
                new_status="failed",
                error_message=reason,
            )
            if updated is None:
                return await self.repository.get_task(task_id)
            if self.muse_direct and updated.to_agent == "muse":
                job = self.muse_direct.jobs.get(task_id)
                # The worker closes its own task. Only an outside cancel must stop Muse.
                if job is not asyncio.current_task():
                    self.muse_direct.cancel(task_id)
            if self.gemini_direct and updated.to_agent == "gemini":
                job = self.gemini_direct.jobs.get(task_id)
                if job is not asyncio.current_task():
                    self.gemini_direct.cancel(task_id)
        await self._emit(
            event_type="task_completed",
            source_agent=updated.to_agent,
            target_agent=updated.from_agent,
            payload={
                "task_id": updated.id,
                "status": updated.status,
                "title": updated.title,
            },
        )
        return updated

    async def wait_for_task(
        self,
        task_id: str,
        timeout_sec: float = 180.0,
    ) -> TaskRead | None:
        """Wait on EventBus until task_id reaches completed/failed or timeout expires."""
        async with self.event_bus.subscribe() as queue:
            current = await self.repository.get_task(task_id)
            if current is None:
                return None
            if current.status in {"completed", "failed"}:
                return current

            deadline = time.monotonic() + max(0.1, timeout_sec)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Timed out waiting for task '{task_id}'")
                event = await asyncio.wait_for(queue.get(), timeout=remaining)
                if (
                    event.event_type == "task_completed"
                    and event.payload.get("task_id") == task_id
                ):
                    latest = await self.repository.get_task(task_id)
                    if latest is not None and latest.status in {"completed", "failed"}:
                        return latest

    async def get_hub_status(self) -> HubStatusRead:
        """Return status summary of all agents and pending task counts."""
        agents = await self.repository.list_agents()
        pending_counts = await self.repository.count_pending_tasks_by_agent()
        summaries = [
            AgentSummary(
                id=agent.id,
                display_name=agent.display_name,
                connection_mode=agent.connection_mode,
                status=self.agent_status(agent),
                last_seen_at=agent.last_seen_at,
                pending_tasks=pending_counts.get(agent.id, 0),
            )
            for agent in agents
        ]
        return HubStatusRead(
            agents=summaries,
            total_pending_tasks=sum(pending_counts.values()),
        )

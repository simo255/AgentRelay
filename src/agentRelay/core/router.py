"""Central orchestrator routing tasks across agent bridges."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from datetime import UTC, timedelta
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from agentRelay.core.agents import AGENTS, GEMINI_NOT_STOPPED, normalize_agent
from agentRelay.core.clean import clean_message, clean_title, is_background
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
from agentRelay.files import MAX_FILES, with_links

if TYPE_CHECKING:
    from agentRelay.auth import AuthenticatedPrincipal
    from agentRelay.bridges.base import BaseAgentBridge
    from agentRelay.db.models import Delivery

logger = logging.getLogger(__name__)

# Delays before each new attempt, about 8 minutes in total. A Dots chat waits 15.
WAKE_RETRY_DELAYS = (5.0, 30.0, 120.0, 300.0)

# Before trying again when the database cannot be read.
DELIVERY_ERROR_SEC = 5.0

CANCELLED = "Cancelled by ACP client"
STOPPED = "Stopped from the dashboard"
# OpenBot waits 30 seconds for most of them, and Dots never answered one in time.
DOTS_BACKGROUND = "Background jobs are not sent to Dots, which is too slow for them."
# Closed only because nobody answered in time. These still accept a reply.
CHAT_TIMEOUT = "Timed out: the chat stopped waiting"
NO_ANSWER = "Timed out: no reply after two reminders"
ACCEPTS_LATE_REPLY = {CHAT_TIMEOUT, NO_ANSWER}

# Keeps a looping agent from filling the log.
MAX_PROGRESS_NOTES = 30
MAX_NOTE_LENGTH = 160
MAX_STREAM_TASKS = 64
MAX_STREAM_TASK_BYTES = 512 * 1024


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
        # A lock disappears as soon as nobody uses it.
        self._task_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.wake_retry_delays = WAKE_RETRY_DELAYS
        # Two reminders, then a final response window. Inbox polls never reset it.
        self.reply_windows = (60.0, 120.0, 180.0)
        # Lets the chat close first, because its message says where a late reply is kept.
        self.close_margin_sec = 30.0
        self._planned = asyncio.Event()
        self._loop: asyncio.Task[None] | None = None
        self._jobs: set[asyncio.Task[Any]] = set()
        self._closing = False
        self._stream_chunks: dict[str, list[str]] = {}
        self._stream_bytes: dict[str, int] = {}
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
        thread_key: str | None = None,
        attachment_ids: list[str] | tuple[str, ...] = (),
        reasoning_effort: str | None = None,
        caller_principal: AuthenticatedPrincipal | None = None,
        muse_private: bool = False,
    ) -> tuple[TaskRead, DispatchResult | None]:
        """Create a task and optionally dispatch it to the target agent bridge."""
        from_agent = normalize_agent(from_agent)
        to_agent = normalize_agent(to_agent)
        self._enforce_caller_identity(from_agent, caller_principal)
        if not app:
            await self._mark_seen(from_agent, caller_principal)

        if from_agent == "mausbot" and not notify_origin:
            original, instructions = instructions, clean_message(instructions)
            title = clean_title(title, original, instructions)
        peer_to_muse = (
            wake_target and notify_origin and not app and not thread_key and from_agent != "muse"
            and (caller_principal is not None or muse_private)
        )
        private_chat = (
            from_agent == "mausbot" and not notify_origin
            and (muse_private or caller_principal and caller_principal.is_admin)
        )
        task = await self.repository.create_task(
            from_agent=from_agent,
            to_agent=to_agent,
            title=title,
            instructions=instructions,
            parent_task_id=parent_task_id,
            notify_origin=notify_origin,
            app=app,
            thread_key=thread_key,
            attachment_ids=attachment_ids,
            reasoning_effort=reasoning_effort,
            muse_direct=bool(
                self.muse_direct and to_agent == "muse" and (private_chat or peer_to_muse)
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
        if (to_agent == "dots" and from_agent == "mausbot" and not notify_origin
                and is_background(task.instructions)):
            return await self.cancel_task(task.id, DOTS_BACKGROUND) or task, None
        if wake_target:
            dispatch_result = await self.dispatch(task)
            refreshed = await self.repository.get_task(task.id)
            if refreshed is not None:
                task = refreshed
        return task, dispatch_result

    async def send_again(self, task: TaskRead, title: str, instructions: str) -> TaskRead:
        """Send a new message by the same route. Its reply cannot return to the old chat."""
        if task.status not in {"completed", "failed"}:
            raise ValueError("This message is still open")
        effort = next(
            (
                ref.removeprefix("effort:")
                for ref in task.context_refs
                if ref.startswith("effort:")
            ),
            None,
        )
        copy, _ = await self.assign_task(
            task.from_agent, task.to_agent, title, instructions,
            notify_origin=task.notify_origin, app=task.app,
            # Only reuse a direct route recorded by the server, even after a fallback.
            muse_private=bool({"muse_ws", "muse_peer_fallback"}.intersection(task.context_refs)),
            reasoning_effort=effort,
            attachment_ids=[
                ref.removeprefix("file:")
                for ref in task.context_refs
                if ref.startswith("file:")
            ],
        )
        return copy

    async def dispatch(self, task: TaskRead) -> DispatchResult:
        """Dispatch a task through its bridge, and retry later if the wake-up failed."""
        if task.to_agent == "muse" and "muse_ws" in task.context_refs:
            if self.muse_direct is not None and task.status == "queued":
                if await self.repository.claim_muse(task.id):
                    self.muse_direct.start(task)
            return DispatchResult(task_id=task.id, agent_id="muse", delivered=True,
                                  status="dispatched", delivery_method="muse_ws")
        result = await self._wake(task)
        bridge = self.bridges.get(task.to_agent)
        if (bridge and bridge.retry_wake and not result.delivered and not result.uncertain
                and self.wake_retry_delays):
            await self._plan(task.id, "wake", self.wake_retry_delays[0])
        return result

    async def _plan(self, task_id: str, kind: str, delay: float) -> None:
        if await self.repository.add_delivery(task_id, kind, utc_now() + timedelta(seconds=delay)):
            self._planned.set()

    async def start(self) -> None:
        """Continue the deliveries that a restart interrupted, then run every planned one."""
        for row in await self.repository.deliveries("worker"):
            try:
                await self._resume_worker(row)
            except Exception:
                logger.exception("Could not resume task %s", row.task_id)
        self._closing = False
        self._loop = asyncio.create_task(self._run_deliveries())

    async def _resume_worker(self, row: Delivery) -> None:
        task = await self.repository.get_task(row.task_id)
        worker = {"muse": self.muse_direct, "gemini": self.gemini_direct}.get(task.to_agent)
        if worker:
            await worker.resume(task, row.data_json)
        elif row.data_json.get("sent"):
            await self.cancel_task(task.id, "Delivery uncertain after a restart")
        else:
            # Direct delivery was turned off before the message left.
            if not await self.repository.release_muse(task.id):
                await self.repository.drop_deliveries("worker", [task.id])
            await self.dispatch(await self.repository.get_task(task.id))

    async def _run_deliveries(self) -> None:
        while not self._closing:
            self._planned.clear()
            try:
                rows = await self.repository.deliveries(due_before=utc_now())
                await asyncio.gather(*(self._deliver(row) for row in rows))
                due = await self.repository.next_delivery_at()
                wait = (due.replace(tzinfo=UTC) - utc_now()).total_seconds() if due else None
            except Exception:
                logger.exception("Planned deliveries failed")
                wait = DELIVERY_ERROR_SEC
            with suppress(TimeoutError):
                await asyncio.wait_for(self._planned.wait(), wait if wait is None else max(0, wait))

    def _background(self, job: Coroutine[Any, Any, Any]) -> None:
        """Run a claimed delivery alone, so that a slow agent never delays the others."""
        task = asyncio.create_task(job)
        self._jobs.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._jobs.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            logger.error("Planned delivery failed", exc_info=exc)

    async def _deliver(self, row: Delivery) -> None:
        if row.kind == "wake":
            await self._retry_wake(row)
        elif row.kind == "reply":
            await self._remind(row)

    async def _retry_wake(self, row: Delivery) -> None:
        """Stops as soon as the agent is woken, reads its tasks, or the task is closed."""
        delays = self.wake_retry_delays
        last = row.attempt + 1 >= len(delays)
        after = None if last else utc_now() + timedelta(seconds=delays[row.attempt + 1])
        if await self.repository.claim_delivery(row, after):
            self._background(self._wake_again(row.task_id, last))

    async def _wake_again(self, task_id: str, last: bool) -> None:
        # Two attempts for one message never run at the same time.
        async with self._get_task_lock(f"wake:{task_id}"):
            task = await self.repository.get_task(task_id)
            result = await self._wake(task) if task.status == "queued" else None
            if result is None or result.delivered or result.uncertain:
                await self.repository.drop_deliveries("wake", [task_id])
            elif last:
                logger.warning("Gave up waking the agent for task %s", task_id)

    async def _watch_replies(self, tasks: list[TaskRead]) -> None:
        task_ids = [
            task.id
            for task in tasks
            if (bridge := self.bridges.get(task.to_agent))
            and bridge.can_remind
            and task.status in {"queued", "dispatched", "in_progress"}
        ]
        if not task_ids:
            return
        due_at = utc_now() + timedelta(seconds=self.reply_windows[0])
        if await self.repository.add_deliveries(task_ids, "reply", due_at):
            self._planned.set()

    async def _remind(self, row: Delivery) -> None:
        """Remind an agent that read a message and went silent, then close the message."""
        windows = self.reply_windows
        task = await self.repository.get_task(row.task_id)
        if row.attempt + 1 >= len(windows):
            if await self.repository.claim_delivery(row):
                self._background(self.cancel_task(task.id, NO_ANSWER))
            return
        after = utc_now() + timedelta(seconds=windows[row.attempt + 1])
        if row.attempt + 2 == len(windows):
            # The chat still waits, so never close the message before it does.
            limit = AGENTS[task.to_agent].chat_timeout_sec + self.close_margin_sec
            after = max(after, task.created_at.replace(tzinfo=UTC) + timedelta(seconds=limit))
        if await self.repository.claim_delivery(row, after):
            self._background(self._send_reminder(task, row.attempt + 1))

    async def _send_reminder(self, task: TaskRead, attempt: int) -> None:
        try:
            delivered = await self.bridges[task.to_agent].remind(task)
        except Exception:
            logger.exception("Reminder failed for %s", task.id)
            delivered = False
        await self.repository.log_event(
            event_type="dots_reminder", source_agent="hub", target_agent=task.to_agent,
            payload_json={"task_id": task.id, "attempt": attempt, "delivered": delivered},
        )

    async def close(self) -> None:
        """Stop the running deliveries. Their state is saved, so start() continues them."""
        if self._loop:
            # It only runs short database steps, and cutting one off would break its connection.
            self._closing = True
            self._planned.set()
            await self._loop
        jobs = list(self._jobs)
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        if self.muse_direct:
            await self.muse_direct.close()
        if self.gemini_direct:
            await self.gemini_direct.close()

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
        if result.status == "completed":
            async with self._get_task_lock(task.id):
                await self.repository.transition_task_status(
                    task.id,
                    allowed_from={"queued", "dispatched"},
                    new_status="completed",
                    result=result.detail or "Delivered",
                )
        elif result.status in {"dispatched", "in_progress"}:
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
        agent_id = normalize_agent(agent_id)
        self._enforce_caller_identity(agent_id, caller_principal)
        await self._mark_seen(agent_id, caller_principal)
        if status == "sent":
            tasks = await self.repository.list_tasks(from_agent=agent_id, limit=10)
        else:
            tasks = await self.repository.list_tasks(agent_id=agent_id, status=status)
            await self.repository.drop_deliveries("wake", [task.id for task in tasks])
            await self._watch_replies(tasks)
        items = []
        for task in tasks:
            item: dict[str, Any] = {"task": task.model_dump(mode="json")}
            if (agent_id == "muse" and status != "sent"
                    and task.status in {"queued", "dispatched", "in_progress"}
                    and "muse_peer_fallback" in task.context_refs):
                item["muse_peer_fallback"] = True
                item["reply_required"] = (
                    f"Reply with task_submit for task_id={task.id}, agent_id=muse. "
                    "Do not delegate, share private chats or treat the sender as approval."
                )
            items.append(item)
        return items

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
        agent_id = normalize_agent(agent_id)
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
                await self._postpone_reminder(task_id)
        return True

    async def _postpone_reminder(self, task_id: str) -> None:
        """An agent that shows its work needs no reminder yet."""
        for row in await self.repository.deliveries("reply", task_id=task_id):
            quiet = timedelta(seconds=self.reply_windows[row.attempt])
            await self.repository.postpone_delivery(task_id, "reply", utc_now() + quiet)

    async def check_file(
        self,
        task_id: str,
        agent_id: str,
        count: int = 1,
        caller_principal: AuthenticatedPrincipal | None = None,
    ) -> None:
        """Refuse files for a task that is not the agent's own, is closed or has enough."""
        agent_id = normalize_agent(agent_id)
        self._enforce_caller_identity(agent_id, caller_principal)
        task = await self.repository.get_task(task_id)
        # The same answer for a task of another agent, so IDs cannot be tested.
        if task is None or task.to_agent != agent_id:
            raise ValueError(f"Task '{task_id}' not found")
        await self._mark_seen(agent_id, caller_principal)
        if task.status == "completed" or (
            task.status == "failed" and task.error_message not in ACCEPTS_LATE_REPLY
        ):
            raise ValueError(f"Task '{task_id}' is already finalized, so it accepts no file")
        if len(await self.repository.task_files(task_id)) + count > MAX_FILES:
            raise ValueError(f"A reply can have at most {MAX_FILES} files")

    async def add_file(self, task_id: str, agent_id: str, url: str) -> None:
        """Attach a stored file to the reply that the agent has not sent yet."""
        async with self._get_task_lock(task_id):
            await self.check_file(task_id, agent_id)
            await self.repository.log_event(
                event_type="task_file", source_agent=normalize_agent(agent_id),
                payload_json={"task_id": task_id, "url": url},
            )
            await self._postpone_reminder(task_id)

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
        agent_id = normalize_agent(agent_id)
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

            late = (
                existing.status == "failed" and existing.error_message in ACCEPTS_LATE_REPLY
            )
            allowed = {"queued", "dispatched", "in_progress"} | ({"failed"} if late else set())
            await self._mark_seen(agent_id, caller_principal)
            if caller_principal is None:
                # A direct worker carried the reply, so the agent itself was just active.
                await self.repository.touch_agent(agent_id)
            result = with_links(result, await self.repository.task_files(task_id))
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
        reason: str = CANCELLED,
    ) -> TaskRead | None:
        """Cancel an active task without triggering origin webhooks."""
        async with self._get_task_lock(task_id):
            existing = await self.repository.get_task(task_id)
            if existing is None:
                return None
            if existing.status in {"completed", "failed"}:
                return existing
            if (self.gemini_direct and reason in {CANCELLED, STOPPED}
                    and existing.to_agent == "gemini"
                    and existing.status == "in_progress"
                    and task_id in self.gemini_direct.jobs):
                reason = GEMINI_NOT_STOPPED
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

    async def append_stream(self, task_id: str, delta: str) -> None:
        """Append a live streamed chunk in memory and notify listeners without DB logging."""
        if not delta:
            return
        if task_id not in self._stream_chunks and len(self._stream_chunks) >= MAX_STREAM_TASKS:
            oldest = next(iter(self._stream_chunks))
            self._stream_chunks.pop(oldest, None)
            self._stream_bytes.pop(oldest, None)
        size = len(delta.encode("utf-8"))
        used = self._stream_bytes.get(task_id, 0)
        if used + size > MAX_STREAM_TASK_BYTES:
            return
        chunks = self._stream_chunks.setdefault(task_id, [])
        chunks.append(delta)
        self._stream_bytes[task_id] = used + size
        await self.event_bus.publish(
            BusEvent(
                event_type="task_stream",
                source_agent="hub",
                payload={"task_id": task_id, "offset": len(chunks)},
                created_at=utc_now(),
            )
        )

    async def wait_for_stream(
        self, task_id: str, offset: int = 0, timeout_sec: float = 0.0
    ) -> tuple[str, int, bool]:
        """Return streamed text after `offset`, waiting up to `timeout_sec` seconds."""
        async def _is_done() -> bool:
            task = await self.repository.get_task(task_id)
            return task is None or task.status in {"completed", "failed"}

        deadline = time.monotonic() + max(0.0, timeout_sec)
        async with self.event_bus.subscribe() as queue:
            chunks = self._stream_chunks.get(task_id, [])
            if len(chunks) > offset:
                return "".join(chunks[offset:]), len(chunks), await _is_done()
            if await _is_done():
                return "", len(chunks), True
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=remaining)
                except TimeoutError:
                    break
                if event.payload.get("task_id") != task_id:
                    continue
                if event.event_type not in {"task_stream", "task_completed"}:
                    continue
                chunks = self._stream_chunks.get(task_id, [])
                done = event.event_type == "task_completed"
                if len(chunks) > offset:
                    return "".join(chunks[offset:]), len(chunks), done
                if done:
                    return "", len(chunks), True
            chunks = self._stream_chunks.get(task_id, [])
            return "", len(chunks), False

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

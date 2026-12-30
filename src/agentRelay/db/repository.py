"""Async CRUD repository for AgentRelay."""

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, delete, func, literal, or_, select, text, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agentRelay.core.agents import AGENTS, GEMINI_DEFAULT_EFFORT
from agentRelay.core.schemas import AgentRead, EventLogRead, TaskRead, TaskSummary
from agentRelay.db.models import Agent, Delivery, EventLog, Task, utc_now

_SQLITE_BIND_CHUNK = 500


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


class AgentRelayRepository:
    """Async repository encapsulating all database operations."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @asynccontextmanager
    async def _write_session(self) -> AsyncIterator[AsyncSession]:
        """Acquire SQLite's write lock upfront to prevent mid-transaction lock upgrades."""
        async with self._session_factory() as session:
            bind = session.bind
            if bind is not None and bind.dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            yield session

    async def seed_default_agents(self) -> None:
        """Ensure the core agents exist in the database."""
        async with self._write_session() as session:
            for spec in AGENTS.values():
                existing = await session.get(Agent, spec.id)
                if existing is None:
                    session.add(
                        Agent(
                            id=spec.id,
                            display_name=spec.name,
                            connection_mode=spec.connection_mode,
                            metadata_json={},
                        )
                    )
                else:
                    existing.connection_mode = spec.connection_mode
            await session.commit()

    async def list_agents(self) -> list[AgentRead]:
        """Return all registered agents ordered by id."""
        async with self._session_factory() as session:
            stmt = select(Agent).order_by(Agent.id)
            rows = (await session.execute(stmt)).scalars().all()
            return [AgentRead.model_validate(row) for row in rows]

    async def get_agent(self, agent_id: str) -> AgentRead | None:
        """Return a single agent by id."""
        async with self._session_factory() as session:
            row = await session.get(Agent, agent_id)
            return AgentRead.model_validate(row) if row else None

    async def touch_agent(self, agent_id: str, status: str = "online") -> AgentRead | None:
        """Update agent last_seen_at and status."""
        async with self._write_session() as session:
            row = await session.get(Agent, agent_id)
            if row is None:
                return None
            row.status = status
            row.last_seen_at = utc_now()
            await session.commit()
            return AgentRead.model_validate(row)

    async def create_task(
        self,
        from_agent: str,
        to_agent: str,
        title: str,
        instructions: str,
        parent_task_id: str | None = None,
        notify_origin: bool = True,
        app: str | None = None,
        thread_key: str | None = None,
        muse_direct: bool = False,
        attachment_ids: Sequence[str] = (),
        reasoning_effort: str | None = None,
    ) -> TaskRead:
        """Insert a new queued task."""
        async with self._session_factory() as session:
            now = utc_now()
            refs = (
                (["muse_ws"] if muse_direct else [])
                + (
                    [f"effort:{reasoning_effort}"]
                    if reasoning_effort and reasoning_effort != GEMINI_DEFAULT_EFFORT
                    else []
                )
                + [f"file:{fid}" for fid in attachment_ids]
            )
            row = Task(
                id=str(uuid4()),
                parent_task_id=parent_task_id,
                from_agent=from_agent,
                to_agent=to_agent,
                title=title,
                instructions=instructions,
                notify_origin=notify_origin,
                app=app,
                thread_key=thread_key,
                context_refs=refs,
                status="queued",
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.commit()
            return TaskRead.model_validate(row)

    async def claim_muse(self, task_id: str) -> bool:
        """Reserve a chat message for the direct worker, together with its saved delivery."""
        async with self._session_factory() as session:
            res = await session.execute(update(Task).where(
                Task.id == task_id, Task.to_agent == "muse", Task.status == "queued",
                Task.context_refs[0].as_string() == "muse_ws",
            ).values(status="dispatched", updated_at=utc_now()))
            if res.rowcount:
                await session.merge(Delivery(task_id=task_id, kind="worker"))
            await session.commit()
            return res.rowcount == 1

    async def release_muse(self, task_id: str) -> bool:
        """Make an unsent direct chat visible to the existing watch exactly once."""
        async with self._write_session() as session:
            row = await session.get(Task, task_id)
            if (
                row is None
                or row.to_agent != "muse"
                or row.status != "dispatched"
                or not row.context_refs
                or row.context_refs[0] != "muse_ws"
            ):
                return False
            worker = await session.get(Delivery, (task_id, "worker"))
            if worker is None or worker.data_json.get("sent"):
                return False
            # Only a worker can grant a peer request access to the watch.
            peer = (
                row.notify_origin and row.from_agent != "muse"
                and not row.app and not row.thread_key
            )
            row.context_refs = (["muse_peer_fallback"] if peer else []) + row.context_refs[1:]
            row.status = "queued"
            row.updated_at = utc_now()
            await session.execute(delete(Delivery).where(Delivery.task_id == task_id))
            await session.commit()
            return True

    async def get_task(self, task_id: str) -> TaskRead | None:
        """Fetch a task by UUID."""
        async with self._session_factory() as session:
            row = await session.get(Task, task_id)
            return TaskRead.model_validate(row) if row else None

    async def list_tasks(
        self,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        *,
        participant: str | None = None,
        from_agent: str | None = None,
        hide_errors: Collection[str] = (),
    ) -> list[TaskRead]:
        """Filter by recipient, status or either end of a conversation."""
        async with self._session_factory() as session:
            stmt = select(Task)
            if participant:
                stmt = stmt.where(or_(Task.from_agent == participant, Task.to_agent == participant))
            if from_agent:
                stmt = stmt.where(Task.from_agent == from_agent)
            if agent_id:
                stmt = stmt.where(Task.to_agent == agent_id)
            if agent_id == "muse":
                stmt = stmt.where(func.coalesce(Task.context_refs[0].as_string(), "") != "muse_ws")
            if status in {"pending", "open"}:
                stmt = stmt.where(Task.status.in_(["queued", "dispatched", "in_progress"]))
            elif status:
                stmt = stmt.where(Task.status == status)
            if hide_errors:
                stmt = stmt.where(func.coalesce(Task.error_message, "").not_in(hide_errors))
            stmt = stmt.order_by(Task.created_at.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [TaskRead.model_validate(row) for row in rows]

    async def list_task_summaries(
        self,
        limit: int = 100,
        *,
        hide_errors: Collection[str] = (),
        follow_ups: Collection[str] = (),
        query: str | None = None,
        match_agents: Collection[str] = (),
    ) -> list[TaskSummary]:
        """Return lightweight task rows without instructions/result blobs for the UI overview."""
        follow_up_expr = (
            or_(*(func.instr(Task.instructions, phrase) > 0 for phrase in follow_ups))
            if follow_ups
            else literal(False)
        ).label("follow_up")
        stmt = select(
            Task.id,
            Task.from_agent,
            Task.to_agent,
            Task.title,
            Task.app,
            Task.status,
            Task.error_message,
            Task.created_at,
            Task.updated_at,
            follow_up_expr,
        )
        if hide_errors:
            stmt = stmt.where(func.coalesce(Task.error_message, "").not_in(hide_errors))
        cleaned = (query or "").strip()
        if cleaned:
            escaped = cleaned.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            conditions = [
                Task.title.ilike(pattern, escape="\\"),
                Task.instructions.ilike(pattern, escape="\\"),
                Task.result.ilike(pattern, escape="\\"),
            ]
            if match_agents:
                agent_ids = list(match_agents)
                conditions.extend([
                    Task.from_agent.in_(agent_ids),
                    Task.to_agent.in_(agent_ids),
                    Task.app.in_(agent_ids),
                ])
            stmt = stmt.where(or_(*conditions))
        stmt = stmt.order_by(Task.created_at.desc()).limit(limit)
        async with self._session_factory() as session:
            rows = (await session.execute(stmt)).all()
            return [
                TaskSummary(
                    id=row.id,
                    from_agent=row.from_agent,
                    to_agent=row.to_agent,
                    title=row.title,
                    app=row.app,
                    status=row.status,
                    error_message=row.error_message,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    follow_up=bool(row.follow_up),
                )
                for row in rows
            ]

    async def gateway_signal(self, agent_id: str) -> tuple[int, str | None]:
        """Count chat requests and unsent Muse fallbacks, with an opaque change key."""
        async with self._session_factory() as session:
            stmt = (
                select(Task.id, Task.status)
                .where(
                    Task.to_agent == agent_id,
                    Task.from_agent == "mausbot",
                    Task.notify_origin.is_(False),
                    func.coalesce(Task.context_refs[0].as_string(), "") != "muse_ws",
                )
                .order_by(Task.created_at.desc())
                .limit(50)
            )
            rows = (await session.execute(stmt)).all()
            pending = sum(row.status in {"queued", "dispatched", "in_progress"} for row in rows)
            markers = [rows[0].id] if rows else []
            if agent_id == "muse":
                # A connection can fail after a newer chat arrived. Include both in the key.
                peers = (await session.scalars(select(Task.id).where(
                    Task.to_agent == "muse",
                    Task.status.in_(["queued", "dispatched", "in_progress"]),
                    Task.context_refs[0].as_string() == "muse_peer_fallback",
                ))).all()
                pending += len(peers)
                markers.extend(sorted(peers))
        return pending, ":".join(markers) or None

    async def abandoned_chats(self, before: datetime) -> list[str]:
        """Return chat messages still open long after their gateway should have closed them."""
        async with self._session_factory() as session:
            return list((await session.execute(
                select(Task.id).where(
                    Task.from_agent == "mausbot",
                    Task.notify_origin.is_(False),
                    Task.status.in_(["queued", "dispatched", "in_progress"]),
                    Task.created_at < before,
                )
            )).scalars())

    async def steer(self, task_id: str, correction: str) -> bool:
        async with self._session_factory() as session:
            result = await session.execute(
                update(Task).where(
                    Task.id == task_id, Task.from_agent == "mausbot", Task.to_agent == "dots",
                    Task.notify_origin.is_(False),
                    Task.status.in_(["queued", "dispatched", "in_progress"]),
                ).values(
                    title="Updated: " + correction[:240],
                    instructions=Task.instructions + "\n\n[User update] (latest takes priority)\n"
                    + correction,
                    steer_unread=True, updated_at=utc_now(),
                )
            )
            await session.commit()
            return result.rowcount == 1

    async def mark_listed(self, task_id: str, instructions: str) -> None:
        # Never acknowledge a correction that arrived after this list snapshot.
        async with self._session_factory() as session:
            await session.execute(
                update(Task).where(Task.id == task_id, Task.instructions == instructions,
                                   Task.steer_unread.is_(True)).values(steer_unread=False)
            )
            await session.commit()

    async def mark_listed_batch(self, items: Collection[tuple[str, str]]) -> None:
        # Never acknowledge a correction that arrived after this list snapshot.
        pairs = list(items)
        if not pairs:
            return
        async with self._session_factory() as session:
            await session.execute(
                update(Task)
                .where(
                    Task.steer_unread.is_(True),
                    or_(
                        *(
                            and_(Task.id == task_id, Task.instructions == instructions)
                            for task_id, instructions in pairs
                        )
                    ),
                )
                .values(steer_unread=False)
            )
            await session.commit()

    async def needs_reread(self, task_id: str) -> bool:
        async with self._session_factory() as session:
            return bool(await session.scalar(
                select(Task.steer_unread).where(Task.id == task_id)
            ))

    async def update_task_status(
        self,
        task_id: str,
        status: str,
        result: str | None = None,
        error_message: str | None = None,
    ) -> TaskRead | None:
        """Update task status and optional result/error."""
        async with self._write_session() as session:
            row = await session.get(Task, task_id)
            if row is None:
                return None
            row.status = status
            if result is not None:
                row.result = result
            if error_message is not None:
                row.error_message = error_message
            row.updated_at = utc_now()
            await session.commit()
            return TaskRead.model_validate(row)

    async def transition_task_status(
        self,
        task_id: str,
        allowed_from: set[str],
        new_status: str,
        result: str | None = None,
        error_message: str | None = None,
    ) -> TaskRead | None:
        """Atomically transition task status only if current status is in allowed_from."""
        async with self._session_factory() as session:
            values: dict[str, Any] = {
                "status": new_status,
                "updated_at": utc_now(),
            }
            if result is not None:
                values["result"] = result
            if error_message is not None:
                values["error_message"] = error_message
            stmt = (
                update(Task)
                .where(Task.id == task_id, Task.status.in_(list(allowed_from)))
                .values(**values)
                .returning(Task)
            )
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                await session.rollback()
                return None
            if new_status in {"completed", "failed"}:
                # Nothing is left to deliver.
                await session.execute(delete(Delivery).where(Delivery.task_id == task_id))
            await session.commit()
            return TaskRead.model_validate(row)

    async def add_delivery(
        self, task_id: str, kind: str, due_at: datetime | None = None
    ) -> bool:
        """Save a step that must happen even after a restart. False if it is already planned."""
        async with self._session_factory() as session:
            session.add(Delivery(task_id=task_id, kind=kind, due_at=due_at))
            try:
                await session.commit()
            except IntegrityError:
                return False
            return True

    async def add_deliveries(
        self, task_ids: Collection[str], kind: str, due_at: datetime | None = None
    ) -> int:
        """Batch-insert delivery steps, ignoring already-planned (task_id, kind) rows."""
        unique_ids = list(dict.fromkeys(task_ids))
        if not unique_ids:
            return 0
        stmt = (
            sqlite_insert(Delivery)
            .values(
                [
                    {
                        "task_id": task_id,
                        "kind": kind,
                        "attempt": 0,
                        "due_at": due_at,
                        "data_json": {},
                    }
                    for task_id in unique_ids
                ]
            )
            .on_conflict_do_nothing(index_elements=["task_id", "kind"])
        )
        async with self._session_factory() as session:
            res = await session.execute(stmt)
            await session.commit()
            return res.rowcount or 0

    async def deliveries(
        self, kind: str | None = None, *, task_id: str | None = None,
        due_before: datetime | None = None,
    ) -> list[Delivery]:
        async with self._session_factory() as session:
            stmt = select(Delivery)
            if kind:
                stmt = stmt.where(Delivery.kind == kind)
            if task_id:
                stmt = stmt.where(Delivery.task_id == task_id)
            if due_before:
                stmt = stmt.where(Delivery.due_at <= due_before)
            return list((await session.execute(stmt.order_by(Delivery.due_at))).scalars())

    async def next_delivery_at(self) -> datetime | None:
        async with self._session_factory() as session:
            return await session.scalar(select(func.min(Delivery.due_at)))

    async def claim_delivery(self, row: Delivery, next_at: datetime | None = None) -> bool:
        """Plan the next attempt, or none, before this one runs, so a crash never repeats it.

        False when the step was postponed or is no longer needed.
        """
        same = (Delivery.task_id == row.task_id, Delivery.kind == row.kind,
                Delivery.attempt == row.attempt, Delivery.due_at == row.due_at)
        stmt = (
            update(Delivery).where(*same).values(attempt=row.attempt + 1, due_at=next_at)
            if next_at else delete(Delivery).where(*same)
        )
        async with self._session_factory() as session:
            res = await session.execute(stmt.execution_options(synchronize_session=False))
            await session.commit()
            return res.rowcount == 1

    async def postpone_delivery(self, task_id: str, kind: str, due_at: datetime) -> None:
        """Move a planned step later, never earlier."""
        async with self._session_factory() as session:
            await session.execute(update(Delivery).where(
                Delivery.task_id == task_id, Delivery.kind == kind, Delivery.due_at < due_at,
            ).values(due_at=due_at))
            await session.commit()

    async def note_delivery(self, task_id: str, data: dict[str, Any]) -> None:
        """Remember how far a direct worker got with a message."""
        async with self._session_factory() as session:
            await session.execute(update(Delivery).where(
                Delivery.task_id == task_id, Delivery.kind == "worker").values(data_json=data))
            await session.commit()

    async def drop_deliveries(self, kind: str, task_ids: Collection[str]) -> None:
        ids = list(task_ids)
        if not ids:
            return
        async with self._session_factory() as session:
            await session.execute(delete(Delivery).where(
                Delivery.kind == kind, Delivery.task_id.in_(ids)))
            await session.commit()

    async def count_pending_tasks_by_agent(self) -> dict[str, int]:
        """Return count of queued/dispatched/in_progress tasks grouped by to_agent."""
        async with self._session_factory() as session:
            stmt = (
                select(Task.to_agent, func.count())
                .where(Task.status.in_(["queued", "dispatched", "in_progress"]))
                .group_by(Task.to_agent)
            )
            rows = (await session.execute(stmt)).all()
            return {agent_id: int(count) for agent_id, count in rows}

    async def log_event(
        self,
        event_type: str,
        source_agent: str,
        target_agent: str | None = None,
        payload_json: dict[str, Any] | None = None,
    ) -> EventLogRead:
        """Persist an event log record."""
        async with self._session_factory() as session:
            row = EventLog(
                event_type=event_type,
                source_agent=source_agent,
                target_agent=target_agent,
                payload_json=payload_json or {},
                created_at=utc_now(),
            )
            session.add(row)
            await session.commit()
            return EventLogRead.model_validate(row)

    async def last_alert(self, key: str) -> datetime | None:
        """Return when this alert was last sent."""
        async with self._session_factory() as session:
            return await session.scalar(
                select(func.max(EventLog.created_at)).where(
                    EventLog.event_type == "alert_sent",
                    func.json_extract(EventLog.payload_json, text("'$.key'")) == key,
                )
            )

    async def last_alerts(self, keys: Sequence[str]) -> dict[str, datetime]:
        """Return when each alert key was last sent."""
        unique_keys = list(dict.fromkeys(keys))
        if not unique_keys:
            return {}
        key_col = func.json_extract(EventLog.payload_json, text("'$.key'"))
        result: dict[str, datetime] = {}
        async with self._session_factory() as session:
            for i in range(0, len(unique_keys), _SQLITE_BIND_CHUNK):
                chunk = unique_keys[i : i + _SQLITE_BIND_CHUNK]
                stmt = (
                    select(key_col, func.max(EventLog.created_at))
                    .where(
                        EventLog.event_type == "alert_sent",
                        key_col.in_(chunk),
                    )
                    .group_by(key_col)
                )
                for key, created_at in (await session.execute(stmt)).all():
                    if key is not None and created_at is not None:
                        result[key] = created_at
        return result

    async def progress_notes(self, task_id: str) -> list[str]:
        """Return what the agent said while working on a task, oldest first."""
        async with self._session_factory() as session:
            note = EventLog.payload_json["note"].as_string()
            stmt = select(note).where(
                EventLog.event_type == "task_progress",
                func.json_extract(EventLog.payload_json, text("'$.task_id'")) == task_id,
            )
            return list((await session.execute(stmt.order_by(EventLog.id))).scalars())

    async def task_files(self, task_id: str) -> list[str]:
        """Return the addresses of the files an agent sent for a task, oldest first."""
        async with self._session_factory() as session:
            stmt = select(EventLog.payload_json["url"].as_string()).where(
                EventLog.event_type == "task_file",
                func.json_extract(EventLog.payload_json, text("'$.task_id'")) == task_id,
            )
            return list((await session.execute(stmt.order_by(EventLog.id))).scalars())

    async def events_for_window(self, task: TaskRead) -> list[EventLogRead]:
        """Return the events recorded while a task was open."""
        async with self._session_factory() as session:
            stmt = select(EventLog).where(EventLog.created_at >= task.created_at)
            if task.status in {"completed", "failed"}:
                stmt = stmt.where(EventLog.created_at <= task.updated_at + timedelta(minutes=1))
            rows = (
                await session.execute(stmt.order_by(EventLog.created_at, EventLog.id).limit(2000))
            ).scalars().all()
            return [EventLogRead.model_validate(row) for row in rows]

    async def events_for_tasks(
        self,
        tasks: list[TaskRead],
        *,
        event_types: Sequence[str] | None = None,
    ) -> dict[str, list[EventLogRead]]:
        """Return events recorded since each task was created, grouped by task id."""
        if not tasks:
            return {}
        grouped: dict[str, list[EventLogRead]] = {task.id: [] for task in tasks}
        if event_types is not None and len(event_types) == 0:
            return grouped
        task_starts = {task.id: _utc(task.created_at) for task in tasks}
        earliest = min(task_starts.values())
        async with self._session_factory() as session:
            stmt = select(EventLog).where(EventLog.created_at >= earliest)
            if event_types is not None:
                stmt = stmt.where(EventLog.event_type.in_(event_types))
            # Filter before materializing payloads, including batch listing events.
            listed = func.json_each(EventLog.payload_json, text("'$.ids'")).table_valued("value")
            ids = list(task_starts)
            stmt = stmt.where(or_(
                func.json_extract(EventLog.payload_json, text("'$.task_id'")).in_(ids),
                select(1).select_from(listed).where(listed.c.value.in_(ids)).exists(),
            ))
            rows = (await session.execute(stmt.order_by(EventLog.id))).scalars().all()
        for row in rows:
            data = row.payload_json
            referenced = {data.get("task_id"), *(data.get("ids") or ())} & task_starts.keys()
            if not referenced:
                continue
            event_at = _utc(row.created_at)
            event: EventLogRead | None = None
            for task_id in referenced:
                if event_at >= task_starts[task_id]:
                    if event is None:
                        event = EventLogRead.model_validate(row)
                    grouped[task_id].append(event)
        return grouped

    async def purge(self, older_than_days: int) -> tuple[int, int]:
        """Delete old finished tasks and old events. Open tasks are always kept."""
        cutoff = utc_now() - timedelta(days=older_than_days)
        old = (Task.status.in_(["completed", "failed"]), Task.updated_at < cutoff)
        async with self._session_factory() as session:
            await session.execute(
                update(Task)
                .where(Task.parent_task_id.in_(select(Task.id).where(*old)))
                .values(parent_task_id=None, updated_at=Task.updated_at)
                .execution_options(synchronize_session=False)
            )
            tasks = await session.execute(
                delete(Task).where(*old).execution_options(synchronize_session=False)
            )
            events = await session.execute(
                delete(EventLog)
                .where(EventLog.created_at < cutoff)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            return tasks.rowcount, events.rowcount

    async def list_active_task_events(
        self,
        task_ids: Collection[str],
        *,
        since: datetime | None = None,
    ) -> list[EventLogRead]:
        """Return agent_woken, mcp_listed, and task_progress events for the given active tasks."""
        ids = list(task_ids)
        if not ids:
            return []
        async with self._session_factory() as session:
            ids_json = func.coalesce(EventLog.payload_json["ids"].as_string(), "")
            stmt = select(EventLog).where(
                or_(
                    (
                        EventLog.event_type.in_(["agent_woken", "task_progress"])
                        & EventLog.payload_json["task_id"].as_string().in_(ids)
                    ),
                    (
                        (EventLog.event_type == "mcp_listed")
                        & or_(*(func.instr(ids_json, task_id) > 0 for task_id in ids))
                    ),
                )
            )
            if since is not None:
                stmt = stmt.where(EventLog.created_at >= since)
            stmt = stmt.order_by(EventLog.id.asc())
            rows = (await session.execute(stmt)).scalars().all()
            return [EventLogRead.model_validate(row) for row in rows]

    async def list_events(self, limit: int = 50) -> list[EventLogRead]:
        """Return recent event logs in reverse chronological order."""
        async with self._session_factory() as session:
            stmt = select(EventLog).order_by(EventLog.id.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [EventLogRead.model_validate(row) for row in rows]

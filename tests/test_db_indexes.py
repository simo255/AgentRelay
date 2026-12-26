"""Tests for composite and SQLite expression indexes and query plans."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, text

from agentRelay.db.database import create_engine_and_sessionmaker, init_db
from agentRelay.db.models import EventLog, Task
from agentRelay.db.repository import AgentRelayRepository

EXPECTED_TASK_INDEXES = {
    "ix_tasks_status",
    "ix_tasks_created_at",
    "ix_tasks_to_agent_created_at",
    "ix_tasks_from_agent_created_at",
    "ix_tasks_to_from_notify_created",
    "ix_tasks_to_agent_status",
    "ix_tasks_status_updated_at",
}

EXPECTED_EVENT_LOG_INDEXES = {
    "ix_event_logs_event_type",
    "ix_event_logs_created_at_id",
    "ix_event_logs_type_task_id_id",
    "ix_event_logs_type_key_created_at",
}


async def _index_names(engine, table: str) -> set[str]:
    async with engine.connect() as conn:
        rows = (await conn.execute(text(f"PRAGMA index_list({table})"))).fetchall()
    return {row[1] for row in rows}


async def _capture_plans(engine, coro_fn) -> tuple[Any, list[tuple[str, list[str]]]]:
    """Run a repository coroutine and return its result plus EXPLAIN QUERY PLAN for each SELECT."""
    captured: list[tuple[str, Any]] = []

    def _before_execute(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            captured.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", _before_execute)
    try:
        result = await coro_fn()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _before_execute)

    plans: list[tuple[str, list[str]]] = []
    async with engine.connect() as conn:
        raw_conn = await conn.get_raw_connection()
        for statement, parameters in captured:
            cursor = await raw_conn.driver_connection.execute(
                f"EXPLAIN QUERY PLAN {statement}", parameters
            )
            rows = await cursor.fetchall()
            await cursor.close()
            plans.append((statement, [row[3] for row in rows]))
    return result, plans


async def _seed_realistic_data(engine, session_factory) -> tuple[str, str]:
    """Seed enough tasks and events for SQLite ANALYZE to use realistic cardinality."""
    base_time = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    agents = ["dots", "muse", "duet", "gemini"]
    statuses = [
        "completed",
        "completed",
        "completed",
        "failed",
        "queued",
        "dispatched",
        "in_progress",
    ]
    sample_closed_id = "task-00010"
    sample_open_id = "task-00011"

    async with session_factory() as session:
        tasks = []
        for i in range(200):
            tid = f"task-{i:05d}"
            created = base_time + timedelta(hours=i)
            if tid == sample_closed_id:
                status = "completed"
            elif tid == sample_open_id:
                status = "queued"
            else:
                status = statuses[i % len(statuses)]
            to_agent = agents[i % len(agents)]
            from_agent = "mausbot" if i % 3 == 0 else agents[(i + 1) % len(agents)]
            notify_origin = not (from_agent == "mausbot" and i % 2 == 1)
            tasks.append(
                Task(
                    id=tid,
                    from_agent=from_agent,
                    to_agent=to_agent,
                    title=f"Task {i}",
                    instructions=f"Do {i}",
                    context_refs=[],
                    notify_origin=notify_origin,
                    status=status,
                    created_at=created,
                    updated_at=created + timedelta(seconds=30),
                )
            )
        session.add_all(tasks)

        events = []
        for j in range(1000):
            task_idx = j % 200
            tid = f"task-{task_idx:05d}"
            created = base_time + timedelta(hours=task_idx, seconds=(j // 200) * 5)
            if j % 10 == 0:
                etype = "alert_sent"
                payload = {"key": f"alert-{j % 20}", "task_id": tid}
            elif j % 3 == 0:
                etype = "task_progress"
                payload = {"task_id": tid, "note": f"note-{j}"}
            elif j % 5 == 0:
                etype = "task_file"
                payload = {"task_id": tid, "url": f"https://example.test/{j}.txt"}
            else:
                etype = "task_created"
                payload = {"task_id": tid}
            events.append(
                EventLog(
                    event_type=etype,
                    source_agent="mausbot",
                    target_agent=agents[j % len(agents)],
                    payload_json=payload,
                    created_at=created,
                )
            )
        session.add_all(events)
        await session.commit()

    async with engine.begin() as conn:
        await conn.execute(text("ANALYZE"))

    return sample_closed_id, sample_open_id


async def test_init_db_creates_all_indexes_on_fresh_database(tmp_path: Path) -> None:
    db_file = tmp_path / "fresh.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        await init_db(engine, session_factory)
        # Idempotent on repeated calls.
        await init_db(engine, session_factory)

        assert EXPECTED_TASK_INDEXES.issubset(await _index_names(engine, "tasks"))
        assert EXPECTED_EVENT_LOG_INDEXES.issubset(await _index_names(engine, "event_logs"))
    finally:
        await engine.dispose()


async def test_init_db_creates_all_indexes_on_preexisting_legacy_database(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        # Simulate an existing database created before composite/expression indexes and
        # before the steer_unread / app / notify_origin columns were added.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE agents (
                        id VARCHAR(32) PRIMARY KEY,
                        display_name VARCHAR(128) NOT NULL,
                        connection_mode VARCHAR(32) NOT NULL,
                        status VARCHAR(32) NOT NULL DEFAULT 'idle',
                        last_seen_at DATETIME,
                        metadata_json JSON NOT NULL DEFAULT '{}'
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE tasks (
                        id VARCHAR(36) PRIMARY KEY,
                        parent_task_id VARCHAR(36),
                        from_agent VARCHAR(32) NOT NULL,
                        to_agent VARCHAR(32) NOT NULL,
                        title VARCHAR(255) NOT NULL,
                        instructions TEXT NOT NULL,
                        context_refs JSON NOT NULL DEFAULT '[]',
                        status VARCHAR(32) NOT NULL DEFAULT 'queued',
                        result TEXT,
                        error_message TEXT,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    )
                    """
                )
            )
            await conn.execute(text("CREATE INDEX ix_tasks_status ON tasks (status)"))
            await conn.execute(
                text(
                    """
                    CREATE TABLE event_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_type VARCHAR(64) NOT NULL,
                        source_agent VARCHAR(32) NOT NULL,
                        target_agent VARCHAR(32),
                        payload_json JSON NOT NULL DEFAULT '{}',
                        created_at DATETIME NOT NULL
                    )
                    """
                )
            )
            await conn.execute(
                text("CREATE INDEX ix_event_logs_event_type ON event_logs (event_type)")
            )

        await init_db(engine, session_factory)

        assert EXPECTED_TASK_INDEXES.issubset(await _index_names(engine, "tasks"))
        assert EXPECTED_EVENT_LOG_INDEXES.issubset(await _index_names(engine, "event_logs"))
    finally:
        await engine.dispose()


async def test_hot_queries_use_expected_indexes_without_temp_btree(tmp_path: Path) -> None:
    db_file = tmp_path / "plans.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        await init_db(engine, session_factory)
        repo = AgentRelayRepository(session_factory)
        closed_id, open_id = await _seed_realistic_data(engine, session_factory)

        # 1. list_tasks ordered by created_at DESC (all, by to_agent, by from_agent)
        tasks_all, plans = await _capture_plans(engine, lambda: repo.list_tasks(limit=50))
        assert len(tasks_all) == 50
        plan_text = "\n".join(plans[0][1])
        assert "ix_tasks_created_at" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        _, plans = await _capture_plans(
            engine, lambda: repo.list_tasks(agent_id="dots", limit=50)
        )
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH tasks USING INDEX ix_tasks_to_agent_created_at" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        _, plans = await _capture_plans(
            engine, lambda: repo.list_tasks(from_agent="mausbot", limit=50)
        )
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH tasks USING INDEX ix_tasks_from_agent_created_at" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        # 2. gateway_signal("muse")
        (pending_muse, latest_muse), plans = await _capture_plans(
            engine, lambda: repo.gateway_signal("muse")
        )
        assert latest_muse is not None
        assert pending_muse >= 0
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH tasks USING INDEX ix_tasks_to_from_notify_created" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        # 3. count_pending_tasks_by_agent
        counts, plans = await _capture_plans(engine, repo.count_pending_tasks_by_agent)
        assert sum(counts.values()) > 0
        plan_text = "\n".join(plans[0][1])
        assert "COVERING INDEX ix_tasks_to_agent_status" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        # 4. events_for_window (closed and open tasks)
        closed_task = await repo.get_task(closed_id)
        open_task = await repo.get_task(open_id)
        assert closed_task is not None and open_task is not None

        events_closed, plans = await _capture_plans(
            engine, lambda: repo.events_for_window(closed_task)
        )
        assert len(events_closed) > 0
        assert events_closed == sorted(events_closed, key=lambda e: (e.created_at, e.id))
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH event_logs USING INDEX ix_event_logs_created_at_id" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        events_open, plans = await _capture_plans(
            engine, lambda: repo.events_for_window(open_task)
        )
        assert len(events_open) > 0
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH event_logs USING INDEX ix_event_logs_created_at_id" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        # 5. task_files
        files, plans = await _capture_plans(engine, lambda: repo.task_files("task-00005"))
        assert len(files) > 0
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH event_logs USING INDEX ix_event_logs_type_task_id_id" in plan_text
        assert "<expr>=?" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        # 6. progress_notes
        notes, plans = await _capture_plans(engine, lambda: repo.progress_notes("task-00003"))
        assert len(notes) > 0
        plan_text = "\n".join(plans[0][1])
        assert "SEARCH event_logs USING INDEX ix_event_logs_type_task_id_id" in plan_text
        assert "<expr>=?" in plan_text
        assert "USE TEMP B-TREE" not in plan_text

        # 7. last_alert
        sent_at, plans = await _capture_plans(engine, lambda: repo.last_alert("alert-10"))
        assert sent_at is not None
        plan_text = "\n".join(plans[0][1])
        plan_text = plan_text.replace("USING COVERING INDEX", "USING INDEX")
        assert "SEARCH event_logs USING INDEX ix_event_logs_type_key_created_at" in plan_text
        assert "<expr>=?" in plan_text
        assert "USE TEMP B-TREE" not in plan_text
    finally:
        await engine.dispose()


async def test_dropping_index_causes_query_plan_regression(tmp_path: Path) -> None:
    """Confirm the EXPLAIN QUERY PLAN check detects a dropped expression index."""
    db_file = tmp_path / "regression.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        await init_db(engine, session_factory)
        repo = AgentRelayRepository(session_factory)
        await _seed_realistic_data(engine, session_factory)

        async with engine.begin() as conn:
            await conn.execute(text("DROP INDEX ix_event_logs_type_task_id_id"))
            await conn.execute(text("ANALYZE"))

        _, plans = await _capture_plans(engine, lambda: repo.task_files("task-00005"))
        plan_text = "\n".join(plans[0][1])
        with pytest.raises(AssertionError):
            assert "ix_event_logs_type_task_id_id" in plan_text
            assert "USE TEMP B-TREE" not in plan_text
    finally:
        await engine.dispose()

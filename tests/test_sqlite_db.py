"""Tests for file-backed SQLite pool, PRAGMAs, WAL concurrency, and query efficiency."""

import asyncio
from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.pool import StaticPool

from agentRelay.core.event_bus import EventBus
from agentRelay.core.router import AgentRouter
from agentRelay.db.database import create_engine_and_sessionmaker, init_db
from agentRelay.db.repository import AgentRelayRepository


async def test_file_backed_sqlite_pragmas_and_pool(tmp_path: Path) -> None:
    """File-backed SQLite configures bounded pool and required PRAGMAs on every connection."""
    db_file = tmp_path / "pragmas.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        assert engine.pool.size() == 5
        assert engine.pool._max_overflow == 5

        await init_db(engine, session_factory)

        # Verify PRAGMAs on multiple concurrent connections from the pool.
        async def _check_connection() -> tuple[str, int, int, int]:
            async with engine.connect() as conn:
                journal_mode = (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar_one()
                synchronous = (await conn.exec_driver_sql("PRAGMA synchronous")).scalar_one()
                busy_timeout = (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one()
                temp_store = (await conn.exec_driver_sql("PRAGMA temp_store")).scalar_one()
                return (
                    str(journal_mode).lower(),
                    int(synchronous),
                    int(busy_timeout),
                    int(temp_store),
                )

        results = await asyncio.gather(*(_check_connection() for _ in range(3)))
        for journal_mode, synchronous, busy_timeout, temp_store in results:
            assert journal_mode == "wal"
            assert synchronous == 1  # NORMAL
            assert busy_timeout == 5000
            assert temp_store == 2  # MEMORY
    finally:
        await engine.dispose()


async def test_in_memory_sqlite_engine_options_unchanged() -> None:
    """In-memory SQLite keeps default StaticPool and is unaffected by file-backed options."""
    engine, session_factory = create_engine_and_sessionmaker("sqlite+aiosqlite:///:memory:")
    try:
        assert isinstance(engine.pool, StaticPool)
        await init_db(engine, session_factory)
        repo = AgentRelayRepository(session_factory)
        agents = await repo.list_agents()
        assert len(agents) > 0
    finally:
        await engine.dispose()


async def test_write_methods_do_not_issue_post_commit_selects(tmp_path: Path) -> None:
    """Repository write methods must not execute post-commit SELECT queries."""
    db_file = tmp_path / "queries.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        await init_db(engine, session_factory)
        repo = AgentRelayRepository(session_factory)

        events: list[tuple[str, str]] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def _on_sql(_conn, _cursor, statement, _params, _context, _executemany) -> None:
            events.append(("sql", statement.strip()))

        @event.listens_for(engine.sync_engine, "commit")
        def _on_commit(_conn) -> None:
            events.append(("commit", "COMMIT"))

        def _assert_no_post_commit_select(method_name: str) -> None:
            commit_indices = [i for i, (kind, _) in enumerate(events) if kind == "commit"]
            assert commit_indices, f"{method_name} did not commit"
            after_commit = [
                stmt
                for kind, stmt in events[commit_indices[-1] + 1 :]
                if kind == "sql" and stmt.upper().startswith("SELECT")
            ]
            assert not after_commit, f"{method_name} issued post-commit SELECT(s): {after_commit}"

        # 1. touch_agent
        events.clear()
        touched = await repo.touch_agent("dots", status="online")
        assert touched is not None
        assert touched.id == "dots"
        assert touched.status == "online"
        assert touched.last_seen_at is not None
        _assert_no_post_commit_select("touch_agent")
        assert await repo.touch_agent("nonexistent") is None

        # 2. create_task
        events.clear()
        created = await repo.create_task("mausbot", "dots", "Title", "Do work")
        assert created.id
        assert created.status == "queued"
        assert created.from_agent == "mausbot"
        assert created.to_agent == "dots"
        _assert_no_post_commit_select("create_task")

        # 3. update_task_status
        events.clear()
        updated = await repo.update_task_status(created.id, "in_progress")
        assert updated is not None
        assert updated.status == "in_progress"
        _assert_no_post_commit_select("update_task_status")
        assert await repo.update_task_status("missing-id", "failed") is None

        # 4. transition_task_status (with delivery deletion)
        assert await repo.add_delivery(created.id, "wake")
        events.clear()
        completed = await repo.transition_task_status(
            created.id,
            allowed_from={"queued", "dispatched", "in_progress"},
            new_status="completed",
            result="All done",
        )
        assert completed is not None
        assert completed.status == "completed"
        assert completed.result == "All done"
        _assert_no_post_commit_select("transition_task_status")
        assert await repo.deliveries(task_id=created.id) == []
        # Re-transitioning a finalized task must return None.
        assert (
            await repo.transition_task_status(
                created.id, allowed_from={"queued", "in_progress"}, new_status="failed"
            )
            is None
        )

        # 5. log_event
        events.clear()
        ev1 = await repo.log_event("task_completed", "dots", "mausbot", {"task_id": created.id})
        assert isinstance(ev1.id, int)
        assert ev1.id >= 1
        assert ev1.event_type == "task_completed"
        _assert_no_post_commit_select("log_event")

        ev2 = await repo.log_event("task_completed", "dots", "mausbot", {"task_id": created.id})
        assert ev2.id > ev1.id
    finally:
        await engine.dispose()


async def test_wal_readers_do_not_block_behind_inflight_writer(tmp_path: Path) -> None:
    """Concurrent list_tasks and get_hub_status reads complete while a write transaction is open."""
    db_file = tmp_path / "wal_nonblocking.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        await init_db(engine, session_factory)
        repo = AgentRelayRepository(session_factory)
        router = AgentRouter(repository=repo, event_bus=EventBus(), bridges={})
        await repo.create_task("mausbot", "dots", "Seeded", "Hello")

        writer_holding_lock = asyncio.Event()
        release_writer = asyncio.Event()

        async def _hold_write_transaction() -> None:
            async with session_factory() as session:
                await session.execute(text("BEGIN IMMEDIATE"))
                await session.execute(
                    text("UPDATE agents SET status = 'online' WHERE id = 'dots'")
                )
                writer_holding_lock.set()
                await release_writer.wait()
                await session.commit()

        writer_task = asyncio.create_task(_hold_write_transaction())
        await writer_holding_lock.wait()
        try:
            async with asyncio.timeout(2.0):
                tasks, hub_status = await asyncio.gather(
                    repo.list_tasks(),
                    router.get_hub_status(),
                )
            assert len(tasks) == 1
            assert hub_status.total_pending_tasks == 1
        finally:
            release_writer.set()
            await writer_task
    finally:
        await engine.dispose()


async def test_concurrent_reads_and_writes_without_lock_errors(tmp_path: Path) -> None:
    """Concurrent list_tasks reads alongside rapid writes succeed with zero OperationalError."""
    db_file = tmp_path / "concurrent.db"
    engine, session_factory = create_engine_and_sessionmaker(
        f"sqlite+aiosqlite:///{db_file.as_posix()}"
    )
    try:
        await init_db(engine, session_factory)
        repo = AgentRelayRepository(session_factory)
        router = AgentRouter(repository=repo, event_bus=EventBus(), bridges={})

        # Pre-create tasks for concurrent submit_task workers.
        submit_targets = [
            await repo.create_task("mausbot", "dots", f"Submit {i}", "work", notify_origin=False)
            for i in range(15)
        ]

        async def _reader(iterations: int) -> None:
            for _ in range(iterations):
                await repo.list_tasks(limit=25)

        async def _creator(worker_id: int, count: int) -> None:
            for i in range(count):
                await repo.create_task("mausbot", "duet", f"W{worker_id}-{i}", "body")

        async def _toucher(iterations: int) -> None:
            for _ in range(iterations):
                await repo.touch_agent("dots")
                await repo.touch_agent("duet")

        async def _submitter(task_id: str) -> None:
            done = await router.submit_task(task_id, "dots", f"result-{task_id}")
            assert done.status == "completed"

        await asyncio.gather(
            _reader(25),
            _reader(25),
            _creator(1, 10),
            _creator(2, 10),
            _toucher(15),
            _toucher(15),
            *(_submitter(t.id) for t in submit_targets),
        )

        all_tasks = await repo.list_tasks(limit=100)
        assert len(all_tasks) == 35
        completed_ids = {t.id for t in all_tasks if t.status == "completed"}
        assert completed_ids == {t.id for t in submit_targets}
    finally:
        await engine.dispose()

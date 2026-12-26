"""Async database engine, session factory, and initialization."""

from pathlib import Path

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agentRelay.db.models import Base
from agentRelay.db.repository import AgentRelayRepository


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    """Create parent directory for file-based SQLite databases."""
    if not database_url.startswith("sqlite"):
        return
    if ":memory:" in database_url:
        return
    # Format: sqlite+aiosqlite:///./data/agentRelay.db or sqlite+aiosqlite:////abs/path.db
    parts = database_url.split(":///", maxsplit=1)
    if len(parts) != 2:
        return
    db_path = parts[1].split("?", maxsplit=1)[0]
    if not db_path:
        return
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)


def create_engine_and_sessionmaker(
    database_url: str,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Create async SQLAlchemy engine and session maker."""
    _ensure_sqlite_parent_dir(database_url)
    options = {}
    if database_url.startswith("sqlite") and ":memory:" not in database_url:
        # SQLite writes one message at a time. Several connections only compete for its lock.
        options = {"pool_size": 1, "max_overflow": 0}
    engine = create_async_engine(database_url, echo=False, future=True, **options)
    if options:
        @event.listens_for(engine.sync_engine, "connect")
        def use_wal(connection, _record) -> None:
            # Fewer disk writes per commit, and still safe after a power cut.
            connection.execute("PRAGMA journal_mode=WAL").close()
    session_factory = async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )
    return engine, session_factory


_COMPOSITE_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_tasks_created_at ON tasks (created_at)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_to_agent_created_at ON tasks (to_agent, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_from_agent_created_at ON tasks (from_agent, created_at)",
    (
        "CREATE INDEX IF NOT EXISTS ix_tasks_to_from_notify_created "
        "ON tasks (to_agent, from_agent, notify_origin, created_at)"
    ),
    "CREATE INDEX IF NOT EXISTS ix_tasks_to_agent_status ON tasks (to_agent, status)",
    "CREATE INDEX IF NOT EXISTS ix_tasks_status_updated_at ON tasks (status, updated_at)",
    "CREATE INDEX IF NOT EXISTS ix_event_logs_created_at_id ON event_logs (created_at, id)",
)

_SQLITE_EXPRESSION_INDEX_DDL: tuple[str, ...] = (
    (
        "CREATE INDEX IF NOT EXISTS ix_event_logs_type_task_id_id "
        "ON event_logs (event_type, json_extract(payload_json, '$.task_id'), id)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS ix_event_logs_type_key_created_at "
        "ON event_logs (event_type, json_extract(payload_json, '$.key'), created_at)"
    ),
)


async def init_db(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Create tables if missing, apply lightweight column migrations, and seed agents."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if engine.dialect.name == "sqlite":
            cols = (await conn.execute(text("PRAGMA table_info(tasks)"))).fetchall()
            col_names = {row[1] for row in cols}
            if "steer_unread" not in col_names:
                await conn.execute(
                    text("ALTER TABLE tasks ADD COLUMN steer_unread BOOLEAN NOT NULL DEFAULT 0")
                )
            if "app" not in col_names:
                await conn.execute(text("ALTER TABLE tasks ADD COLUMN app VARCHAR(32)"))
            if "notify_origin" not in col_names:
                await conn.execute(
                    text(
                        "ALTER TABLE tasks ADD COLUMN notify_origin BOOLEAN NOT NULL DEFAULT 1"
                    )
                )
        for ddl in _COMPOSITE_INDEX_DDL:
            await conn.execute(text(ddl))
        if engine.dialect.name == "sqlite":
            for ddl in _SQLITE_EXPRESSION_INDEX_DDL:
                await conn.execute(text(ddl))
            await conn.execute(text("ANALYZE"))
    repo = AgentRelayRepository(session_factory)
    await repo.seed_default_agents()

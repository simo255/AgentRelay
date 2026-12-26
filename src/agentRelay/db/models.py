"""SQLAlchemy 2.0 async ORM models."""

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    """Return timezone-aware UTC timestamp."""
    return datetime.now(UTC)


class Base(DeclarativeBase):
    """Base declarative class."""


class Agent(Base):
    """Registered agent actor in the hub."""

    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    connection_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="idle", nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class Task(Base):
    """Inter-agent task queue item."""

    __tablename__ = "tasks"
    __table_args__ = (
        Index("ix_tasks_created_at", "created_at"),
        Index("ix_tasks_to_agent_created_at", "to_agent", "created_at"),
        Index("ix_tasks_from_agent_created_at", "from_agent", "created_at"),
        Index(
            "ix_tasks_to_from_notify_created",
            "to_agent",
            "from_agent",
            "notify_origin",
            "created_at",
        ),
        Index("ix_tasks_to_agent_status", "to_agent", "status"),
        Index("ix_tasks_status_updated_at", "status", "updated_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    parent_task_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("tasks.id"), nullable=True
    )
    from_agent: Mapped[str] = mapped_column(String(32), ForeignKey("agents.id"), nullable=False)
    to_agent: Mapped[str] = mapped_column(String(32), ForeignKey("agents.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    # Internal delivery reservations. Existing databases require a non-null list.
    context_refs: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    steer_unread: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    # The chat app, when it is not OpenMausBot. Shown to agents as from_agent.
    app: Mapped[str | None] = mapped_column(String(32), nullable=True)
    thread_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notify_origin: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), index=True, default="queued", nullable=False)
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )


class Delivery(Base):
    """What AgentRelay must still do for an open task, so that a restart forgets nothing.

    wake: send a failed wake-up again. reply: remind an agent that read the message.
    worker: a direct worker holds the message. data_json says whether it was sent.
    """

    __tablename__ = "deliveries"

    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("tasks.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
    data_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)


class EventLog(Base):
    """Persistent audit log of hub events."""

    __tablename__ = "event_logs"
    __table_args__ = (
        Index("ix_event_logs_created_at_id", "created_at", "id"),
        Index("ix_event_logs_type_created", "event_type", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    source_agent: Mapped[str] = mapped_column(String(32), nullable=False)
    target_agent: Mapped[str | None] = mapped_column(String(32), nullable=True)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

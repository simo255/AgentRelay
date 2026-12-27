"""Pydantic v2 schemas for AgentRelay."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from agentRelay.core.agents import GEMINI_EFFORT_VALUES, normalize_gemini_effort
from agentRelay.core.apps import OTHER_APPS

_THREAD_KEY_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
_FILE_ID_RE = re.compile(r"^[\w-]{43}$", re.ASCII)

ConnectionMode = Literal["mcp_push", "mcp_pull", "local_hub"]
AgentStatus = Literal["active", "ready", "asleep", "disconnected"]
TaskStatus = Literal["queued", "dispatched", "in_progress", "completed", "failed"]
EventType = Literal[
    "task_created",
    "agent_woken",
    "task_progress",
    "task_stream",
    "task_completed",
    "sync_error",
]


class AgentRead(BaseModel):
    """Public representation of a registered agent."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    display_name: str
    connection_mode: str
    status: str
    last_seen_at: datetime | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)


class TaskCreate(BaseModel):
    """Payload to assign a new inter-agent task."""

    from_agent: str
    to_agent: str
    title: str = Field(..., min_length=1, max_length=255)
    instructions: str = Field(..., min_length=1)
    parent_task_id: str | None = None
    wake_target: bool = True
    notify_origin: bool = True
    # The chat app, when it is not OpenMausBot.
    app: str | None = None
    thread_key: str | None = Field(default=None, max_length=128)
    attachment_ids: list[str] = Field(default_factory=list, max_length=8)
    reasoning_effort: str | None = Field(default=None, max_length=32)

    @field_validator("reasoning_effort")
    @classmethod
    def _valid_reasoning_effort(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = normalize_gemini_effort(value)
        if normalized is None:
            raise ValueError(
                f"Unknown reasoning_effort. Must be one of: {list(GEMINI_EFFORT_VALUES)}"
            )
        return normalized

    @field_validator("attachment_ids")
    @classmethod
    def _valid_attachment_ids(cls, value: list[str]) -> list[str]:
        for item in value:
            if not _FILE_ID_RE.fullmatch(item):
                raise ValueError("Invalid attachment_id")
        return value

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str | None) -> str | None:
        if value is not None and value not in OTHER_APPS:
            raise ValueError(f"Unknown app. Must be one of: {sorted(OTHER_APPS)}")
        return value

    @field_validator("thread_key")
    @classmethod
    def _valid_thread_key(cls, value: str | None) -> str | None:
        if value is not None and not _THREAD_KEY_RE.fullmatch(value):
            raise ValueError("Invalid thread_key")
        return value


class TaskRead(BaseModel):
    """Public representation of a task."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    parent_task_id: str | None = None
    from_agent: str
    to_agent: str
    title: str
    instructions: str
    notify_origin: bool = True
    # Agents and the dashboard see it as from_agent. The code keeps "mausbot" for every chat app.
    app: str | None = Field(default=None, exclude=True)
    thread_key: str | None = Field(default=None, exclude=True)
    context_refs: list[str] = Field(default_factory=list, exclude=True)
    status: str
    result: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime

    @property
    def sender(self) -> str:
        """The name to show for the sender: the chat app when it is not OpenMausBot."""
        return self.app or self.from_agent

    @field_serializer("from_agent")
    def _show_sender(self, _value: str) -> str:
        return self.sender


@dataclass(slots=True)
class TaskSummary:
    """Lightweight task representation for the exchanges overview list."""

    id: str
    from_agent: str
    to_agent: str
    title: str
    app: str | None
    status: str
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    follow_up: bool = False

    @property
    def sender(self) -> str:
        """The name to show for the sender: the chat app when it is not OpenMausBot."""
        return self.app or self.from_agent


class TaskSubmit(BaseModel):
    """Payload to complete or fail a task."""

    agent_id: str
    result: str
    status: Literal["completed", "failed"] = "completed"
    error_message: str | None = None


class DispatchResult(BaseModel):
    """Result returned by an agent bridge when waking/dispatching a task."""

    task_id: str
    agent_id: str
    delivered: bool
    status: str
    delivery_method: str
    detail: str | None = None
    # True when the agent may have received it: sending it again could repeat the work.
    uncertain: bool = False


class EventLogRead(BaseModel):
    """Public representation of an event log entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    event_type: str
    source_agent: str
    target_agent: str | None = None
    payload_json: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class AgentSummary(BaseModel):
    """Agent status plus pending task count."""

    id: str
    display_name: str
    connection_mode: str
    status: AgentStatus
    last_seen_at: datetime | None = None
    pending_tasks: int = 0


class HubStatusRead(BaseModel):
    """Overall status of the AgentRelay."""

    agents: list[AgentSummary]
    total_pending_tasks: int


class BusEvent(BaseModel):
    """In-memory pub/sub event emitted across the hub."""

    event_type: EventType
    source_agent: str
    target_agent: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

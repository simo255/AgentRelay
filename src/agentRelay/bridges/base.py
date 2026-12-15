"""Abstract base interface for all AgentRelay agent bridges."""

from abc import ABC, abstractmethod

from agentRelay.core.schemas import DispatchResult, TaskRead


class BaseAgentBridge(ABC):
    """Contract that every agent bridge must implement."""

    agent_id: str

    @abstractmethod
    async def wake(self, task: TaskRead) -> DispatchResult:
        """Wake or notify the target agent about a newly assigned task."""

    @abstractmethod
    async def healthcheck(self) -> bool:
        """Return True if the bridge/agent channel is healthy."""

    async def notify_task_completed(self, task: TaskRead) -> None:
        """Optional hook called when a task initiated by this agent completes."""
        return None

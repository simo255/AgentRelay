"""Abstract base interface for all AgentRelay agent bridges."""

from abc import ABC, abstractmethod

from agentRelay.core.schemas import DispatchResult, TaskRead


class BaseAgentBridge(ABC):
    """Contract that every agent bridge must implement."""

    agent_id: str
    # True when a failed wake-up should be sent again after a delay.
    retry_wake: bool = False
    # True when the bridge has a remind(task) method, for an agent that read a task and went silent.
    can_remind: bool = False

    @abstractmethod
    async def wake(self, task: TaskRead) -> DispatchResult:
        """Wake or notify the target agent about a newly assigned task."""

    @abstractmethod
    async def healthcheck(self) -> bool:
        """Return True if the bridge/agent channel is healthy."""

    async def notify_task_completed(self, task: TaskRead) -> None:
        """Optional hook called when a task initiated by this agent completes."""
        return None

"""Agents without a wake channel: their tasks wait until they call task_list."""

from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.core.schemas import DispatchResult, TaskRead


class InboxBridge(BaseAgentBridge):
    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id

    async def wake(self, task: TaskRead) -> DispatchResult:
        return DispatchResult(
            task_id=task.id,
            agent_id=self.agent_id,
            delivered=True,
            status="queued",
            delivery_method="mcp_inbox",
            detail="Task placed in the MCP inbox",
        )

    async def healthcheck(self) -> bool:
        return True

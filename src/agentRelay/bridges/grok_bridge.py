"""Deliver wake-ups to a Grok Bot webhook routine, signed as Standard Webhooks."""

import json
import logging
import time
from typing import Any
from uuid import uuid4

import httpx

from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.core.schemas import DispatchResult, TaskRead
from agentRelay.mcp_server.events import sign_standard_webhook

logger = logging.getLogger(__name__)


class GrokBridge(BaseAgentBridge):
    agent_id = "grok"

    def __init__(
        self,
        url: str = "",
        secret: str = "",
        timeout_sec: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.url = url.strip()
        self.secret = secret.strip()
        self.timeout_sec = timeout_sec
        self._client: httpx.AsyncClient | None = client
        self._owns_client = client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout_sec)
            self._owns_client = True
        return self._client

    async def close(self) -> None:
        if self._client is not None and self._owns_client and not self._client.is_closed:
            await self._client.aclose()
        if self._owns_client:
            self._client = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.secret)

    @property
    def retry_wake(self) -> bool:
        return self.configured

    @property
    def can_remind(self) -> bool:
        return self.configured

    async def send_event(self, payload: dict[str, Any]) -> bool:
        if not self.configured:
            return False
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        headers = {"Content-Type": "application/json"}
        if self.secret.startswith("whsec_"):
            delivery, now = f"msg_{uuid4().hex}", str(int(time.time()))
            headers["webhook-id"] = delivery
            headers["webhook-timestamp"] = now
            headers["webhook-signature"] = sign_standard_webhook(self.secret, delivery, now, body)
        else:
            headers["Authorization"] = f"Bearer {self.secret}"
        client = self._get_client()
        response = await client.post(self.url, content=body.encode("utf-8"), headers=headers)
        response.raise_for_status()
        return True

    def _payload(self, event: str, task: TaskRead) -> dict[str, Any]:
        return {
            "type": event,
            "event": event,
            "task_id": task.id,
            "from_agent": task.from_agent,
            "to_agent": task.to_agent,
            "title": task.title,
            "instructions": task.instructions,
            "message": (
                f"Task {task.id} from {task.from_agent} ({task.title}). "
                'Call task_list with agent_id "grok", complete it, and reply with '
                'task_submit using agent_id "grok".'
            ),
        }

    async def wake(self, task: TaskRead) -> DispatchResult:
        if not self.configured:
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=True,
                status="queued",
                delivery_method="mcp_inbox",
                detail="Task placed in the MCP inbox",
            )
        try:
            await self.send_event(self._payload("task.assigned", task))
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=True,
                status="dispatched",
                delivery_method="grok_webhook",
                detail="Wake-up webhook delivered to Grok Bot",
            )
        except httpx.HTTPError as exc:
            logger.warning("Grok webhook dispatch failed: %s", type(exc).__name__)
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=False,
                status="queued",
                delivery_method="grok_webhook_fallback",
                detail=f"Grok webhook unreachable: {type(exc).__name__}",
                uncertain=not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
            )

    async def remind(self, task: TaskRead) -> bool:
        if not self.configured:
            return False
        try:
            return await self.send_event(self._payload("task.reminder", task))
        except httpx.HTTPError as exc:
            logger.warning("Grok reminder webhook failed: %s", type(exc).__name__)
            return False

    async def healthcheck(self) -> bool:
        return True

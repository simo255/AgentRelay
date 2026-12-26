"""Deliver alerts and tasks to a webhook routine of OpenBot, signed as Standard Webhooks."""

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


class OpenBotAlerts(BaseAgentBridge):
    agent_id = "mausbot"

    def __init__(
        self,
        url: str,
        secret: str,
        timeout_sec: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.url = url
        self.secret = secret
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

    async def send_event(self, payload: dict[str, Any]) -> bool:
        if not self.configured:
            return False
        body = json.dumps(payload, ensure_ascii=False)
        delivery, now = f"msg_{uuid4().hex}", str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "webhook-id": delivery,
            "webhook-timestamp": now,
            "webhook-signature": sign_standard_webhook(self.secret, delivery, now, body),
        }
        client = self._get_client()
        response = await client.post(self.url, content=body.encode(), headers=headers)
        response.raise_for_status()
        return True

    async def wake(self, task: TaskRead) -> DispatchResult:
        if not self.configured:
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=False,
                status="queued",
                delivery_method="openbot_queue_fallback",
                detail="No OPENBOT_WEBHOOK_URL or OPENBOT_WEBHOOK_SECRET configured",
            )
        payload = {
            "type": "task.assigned",
            "event": "task.assigned",
            "task_id": task.id,
            "from_agent": task.from_agent,
            "to_agent": task.to_agent,
            "title": task.title,
            "instructions": task.instructions,
            "message": f"Message from {task.from_agent} ({task.title}):\n{task.instructions}",
        }
        try:
            await self.send_event(payload)
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=True,
                status="completed",
                delivery_method="openbot_webhook",
                detail="Delivered to OpenBot",
            )
        except httpx.HTTPError as exc:
            logger.warning("OpenBot dispatch failed: %s", type(exc).__name__)
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=False,
                status="queued",
                delivery_method="openbot_queue_fallback",
                detail=f"OpenBot unreachable: {type(exc).__name__}",
                uncertain=not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
            )

    async def notify_task_completed(self, task: TaskRead) -> None:
        if not self.configured:
            return
        payload = {
            "type": "task.completed",
            "event": "task.completed",
            "task_id": task.id,
            "from_agent": task.from_agent,
            "to_agent": task.to_agent,
            "title": task.title,
            "status": task.status,
            "result": task.result,
            "error_message": task.error_message,
            "message": (
                f"Reply from {task.to_agent} ({task.title}):\n"
                f"{task.result or task.error_message or task.status}"
            ),
        }
        try:
            await self.send_event(payload)
        except httpx.HTTPError as exc:
            logger.warning(
                "Failed to notify OpenBot webhook on completion: %s", type(exc).__name__
            )

    async def send_alert(self, text: str) -> bool:
        if not self.configured:
            return False
        try:
            return await self.send_event({"type": "alert", "message": text})
        except httpx.HTTPError as exc:
            logger.warning("Failed to send an alert to OpenBot: %s", type(exc).__name__)
            return False

    async def healthcheck(self) -> bool:
        return self.configured

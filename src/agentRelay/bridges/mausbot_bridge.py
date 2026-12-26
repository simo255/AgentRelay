"""OpenMausBot bridge for outbound webhooks and MausBot MCP handoff."""

import logging
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from agentRelay.bridges.base import BaseAgentBridge
from agentRelay.core.schemas import DispatchResult, TaskRead
from agentRelay.mcp_server.events import redact_webhook_url

logger = logging.getLogger(__name__)


def hide_hook(text: str) -> str:
    """OpenMausBot webhook paths contain their secret."""
    return re.sub(r"/hooks/[^\s\"']+", "/hooks/***", text)


def _redact_logged_url(match: re.Match[str]) -> str:
    raw_url = match.group(0)
    origin = redact_webhook_url(raw_url)
    if origin == "<invalid-url>":
        return origin
    parsed = urlparse(raw_url)
    if parsed.path.startswith("/hooks/"):
        return f"{origin}/hooks/***"
    if parsed.path and parsed.path != "/":
        return f"{origin}/***"
    if parsed.query or parsed.fragment:
        return f"{origin}?***"
    return origin


class _HideHookFilter(logging.Filter):
    """httpx logs every request URL. Webhook paths and queries can contain secrets."""

    def filter(self, record: logging.LogRecord) -> bool:
        text = re.sub(r"https?://[^\s\"']+", _redact_logged_url, record.getMessage())
        text = re.sub(r"\?[^\s\"']+", "?***", hide_hook(text))
        record.msg, record.args = text, ()
        return True


logging.getLogger("httpx").addFilter(_HideHookFilter())


class MausBotBridge(BaseAgentBridge):
    """Bridge for OpenMausBot (local or remote VPS webhook + MCP handoff)."""

    agent_id = "mausbot"

    def __init__(
        self,
        webhook_url: str = "",
        webhook_secret: str = "",
        mcp_url: str = "",
        timeout_sec: float = 15.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.webhook_url = webhook_url
        self.webhook_secret = webhook_secret
        self.mcp_url = mcp_url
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
    def retry_wake(self) -> bool:
        return bool(self.webhook_url or self.mcp_url)

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.webhook_secret:
            headers["X-MausBot-Secret"] = self.webhook_secret
            headers["Authorization"] = f"Bearer {self.webhook_secret}"
        return headers

    async def _post_webhook(self, payload: dict[str, Any]) -> bool:
        if not self.webhook_url:
            return False
        client = self._get_client()
        resp = await client.post(
            self.webhook_url, json=payload, headers=self._build_headers()
        )
        resp.raise_for_status()
        return True

    async def _call_mausbot_mcp(self, task: TaskRead) -> bool:
        if not self.mcp_url:
            return False
        rpc_payload = {
            "jsonrpc": "2.0",
            "id": task.id,
            "method": "tools/call",
            "params": {
                "name": "hand_off_task",
                "arguments": {
                    "task_id": task.id,
                    "from_agent": task.from_agent,
                    "title": task.title,
                    "instructions": task.instructions,
                },
            },
        }
        client = self._get_client()
        resp = await client.post(
            self.mcp_url, json=rpc_payload, headers=self._build_headers()
        )
        resp.raise_for_status()
        return True

    async def wake(self, task: TaskRead) -> DispatchResult:
        payload = {
            "event": "task.assigned",
            "task_id": task.id,
            "from_agent": task.from_agent,
            "to_agent": task.to_agent,
            "title": task.title,
            "instructions": task.instructions,
        }
        try:
            if await self._post_webhook(payload):
                return DispatchResult(
                    task_id=task.id,
                    agent_id=self.agent_id,
                    delivered=True,
                    status="dispatched",
                    delivery_method="mausbot_webhook",
                    detail="Delivered task to MausBot webhook",
                )
            if await self._call_mausbot_mcp(task):
                return DispatchResult(
                    task_id=task.id,
                    agent_id=self.agent_id,
                    delivered=True,
                    status="dispatched",
                    delivery_method="mausbot_mcp",
                    detail=f"Delivered task via MausBot MCP ({self.mcp_url})",
                )
        except httpx.HTTPError as exc:
            logger.warning("MausBot dispatch failed: %s", hide_hook(str(exc)))
            return DispatchResult(
                task_id=task.id,
                agent_id=self.agent_id,
                delivered=False,
                status="queued",
                delivery_method="mausbot_queue_fallback",
                detail=f"MausBot unreachable: {hide_hook(str(exc))}",
                uncertain=not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
            )

        return DispatchResult(
            task_id=task.id,
            agent_id=self.agent_id,
            delivered=False,
            status="queued",
            delivery_method="mausbot_queue_fallback",
            detail="No MAUSBOT_WEBHOOK_URL or MAUSBOT_MCP_URL configured",
        )

    async def notify_task_completed(self, task: TaskRead) -> None:
        if not self.webhook_url:
            return
        payload = {
            "event": "task.completed",
            "task_id": task.id,
            "from_agent": task.from_agent,
            "to_agent": task.to_agent,
            "title": task.title,
            "status": task.status,
            "result": task.result,
            "error_message": task.error_message,
        }
        try:
            await self._post_webhook(payload)
        except httpx.HTTPError as exc:
            logger.warning(
                "Failed to notify MausBot webhook on completion: %s", hide_hook(str(exc))
            )

    async def send_alert(self, text: str) -> bool:
        """Show a problem to the user. Return False if it was not delivered."""
        try:
            return await self._post_webhook({"event": "alert", "message": text})
        except httpx.HTTPError as exc:
            logger.warning("Failed to send an alert to MausBot: %s", hide_hook(str(exc)))
            return False

    async def healthcheck(self) -> bool:
        return bool(self.webhook_url or self.mcp_url)

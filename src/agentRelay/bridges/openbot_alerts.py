"""Send alerts to a webhook routine of OpenBot, signed as Standard Webhooks."""

import json
import logging
import time
from uuid import uuid4

import httpx

from agentRelay.mcp_server.events import sign_standard_webhook

logger = logging.getLogger(__name__)


class OpenBotAlerts:
    def __init__(self, url: str, secret: str, timeout_sec: float = 15.0) -> None:
        self.url = url
        self.secret = secret
        self.timeout_sec = timeout_sec

    async def send_alert(self, text: str) -> bool:
        if not self.url or not self.secret:
            return False
        body = json.dumps({"type": "alert", "message": text}, ensure_ascii=False)
        delivery, now = f"msg_{uuid4().hex}", str(int(time.time()))
        headers = {
            "Content-Type": "application/json",
            "webhook-id": delivery,
            "webhook-timestamp": now,
            "webhook-signature": sign_standard_webhook(self.secret, delivery, now, body),
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout_sec) as client:
                response = await client.post(self.url, content=body.encode(), headers=headers)
                response.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            logger.warning("Failed to send an alert to OpenBot: %s", type(exc).__name__)
            return False

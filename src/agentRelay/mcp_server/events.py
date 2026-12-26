"""MCP Events manager for real-time agent wakeups (OpenAI Dots MCP Events 2.0)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from agentRelay.core.agents import normalize_agent
from agentRelay.core.private_state import write_private_json

logger = logging.getLogger(__name__)

def sign_standard_webhook(
    secret: str, webhook_id: str, timestamp: str, raw_body: str
) -> str:
    """Compute Standard Webhooks v1,<base64(HMAC-SHA256)> signature."""
    raw_secret = secret[6:] if secret.startswith("whsec_") else secret
    try:
        key_bytes = base64.b64decode(raw_secret)
    except Exception:
        key_bytes = raw_secret.encode("utf-8")
    signed_content = f"{webhook_id}.{timestamp}.{raw_body}".encode()
    digest = hmac.new(key_bytes, signed_content, hashlib.sha256).digest()
    return f"v1,{base64.b64encode(digest).decode('ascii')}"


def _is_disallowed_ip(ip_str: str) -> bool:
    addr = ipaddress.ip_address(ip_str)
    if not addr.is_global:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return not addr.ipv4_mapped.is_global
    return False


def redact_webhook_url(url: str) -> str:
    """Return only scheme://host[:port] for safe logging, dropping credentials, path, and query."""
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return "<invalid-url>"
    if not scheme or not host:
        return "<invalid-url>"
    formatted_host = f"[{host}]" if ":" in host else host
    default_port = {"http": 80, "https": 443}.get(scheme)
    if port is not None and port != default_port:
        return f"{scheme}://{formatted_host}:{port}"
    return f"{scheme}://{formatted_host}"


def _format_pinned_host(pinned_ip: str) -> str:
    return f"[{pinned_ip}]" if ":" in pinned_ip and not pinned_ip.startswith("[") else pinned_ip


def validate_webhook_url(url: str) -> tuple[httpx.URL, str]:
    """Reject non-HTTPS, local, private, CGNAT, link-local, or metadata webhook URLs (SSRF guard).

    Returns the parsed httpx.URL and the first validated global IP address to pin.
    """
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise ValueError(f"Invalid delivery.url: {exc}") from exc

    if target.scheme.lower() != "https":
        raise ValueError("Invalid delivery.url: must use https://")
    host = target.raw_host.decode("ascii").strip().lower().strip("[]")
    if not host:
        raise ValueError("Invalid delivery.url: missing host")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(
        (".local", ".internal", ".localhost")
    ):
        raise ValueError("Invalid delivery.url: internal hostnames are forbidden")

    try:
        if _is_disallowed_ip(host):
            raise ValueError("Invalid delivery.url: private or loopback IP is forbidden")
        return target, host
    except ValueError as exc:
        if "forbidden" in str(exc):
            raise

    port = target.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"Invalid delivery.url: DNS resolution failed ({exc})") from exc

    if not infos:
        raise ValueError("Invalid delivery.url: host did not resolve")
    pinned_ip = ""
    for info in infos:
        sockaddr = info[4]
        ip_str = str(sockaddr[0]).split("%", maxsplit=1)[0]
        if _is_disallowed_ip(ip_str):
            raise ValueError("Invalid delivery.url: resolves to forbidden internal IP")
        if not pinned_ip:
            pinned_ip = ip_str
    return target, pinned_ip


async def _post_pinned_webhook(
    url: str,
    *,
    content: str,
    headers: dict[str, str],
    client: httpx.AsyncClient | None = None,
) -> httpx.Response:
    """Validate and resolve a webhook URL immediately before POSTing to the pinned IP."""
    target, pinned_ip = await asyncio.to_thread(validate_webhook_url, url)
    original_host = target.raw_host.decode("ascii").strip("[]")
    pinned_url = target.copy_with(host=_format_pinned_host(pinned_ip))
    pinned_headers = {**headers, "Host": target.netloc.decode("ascii")}
    extensions = {"sni_hostname": original_host}

    if client is not None:
        return await client.post(
            pinned_url,
            content=content,
            headers=pinned_headers,
            extensions=extensions,
        )
    async with httpx.AsyncClient(
        timeout=10.0, follow_redirects=False, trust_env=False
    ) as own_client:
        return await own_client.post(
            pinned_url,
            content=content,
            headers=pinned_headers,
            extensions=extensions,
        )


@dataclass
class MCPEventSubscription:
    """Persisted webhook subscription registered via events/subscribe."""

    subscription_id: str
    event_name: str
    to_agent: str
    url: str
    secret: str
    refresh_before: str


def is_current(sub: MCPEventSubscription) -> bool:
    """False once the renewal date that the client was given has passed or cannot be read."""
    try:
        until = datetime.fromisoformat(sub.refresh_before)
    except (TypeError, ValueError):
        return False
    return (until if until.tzinfo else until.replace(tzinfo=UTC)) > datetime.now(UTC)


class MCPEventManager:
    """Tracks live MCP Event subscribers, persisted webhooks, and outbound pushes."""

    def __init__(
        self,
        event_webhook_url: str = "",
        subscriptions_path: str = "",
        max_concurrency: int = 8,
        webhook_client: httpx.AsyncClient | None = None,
        subscription_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.event_webhook_url = event_webhook_url
        self._subscriptions_path = Path(subscriptions_path) if subscriptions_path else None
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.subscriptions: dict[str, MCPEventSubscription] = {}
        self._max_concurrency = max(1, max_concurrency)
        self._delivery_semaphore = asyncio.Semaphore(self._max_concurrency)
        self._webhook_client: httpx.AsyncClient | None = webhook_client
        self._owns_webhook_client = webhook_client is None
        self._subscription_client: httpx.AsyncClient | None = subscription_client
        self._owns_subscription_client = subscription_client is None
        self._load_subscriptions()

    def _get_webhook_client(self) -> httpx.AsyncClient:
        if self._webhook_client is None or self._webhook_client.is_closed:
            self._webhook_client = httpx.AsyncClient(timeout=10.0)
            self._owns_webhook_client = True
        return self._webhook_client

    def _get_subscription_client(self) -> httpx.AsyncClient:
        if self._subscription_client is None or self._subscription_client.is_closed:
            self._subscription_client = httpx.AsyncClient(
                timeout=10.0, follow_redirects=False, trust_env=False,
                # Different TLS hostnames may share one pinned IP.
                limits=httpx.Limits(max_keepalive_connections=0),
            )
            self._owns_subscription_client = True
        return self._subscription_client

    async def close(self) -> None:
        if (
            self._webhook_client is not None
            and self._owns_webhook_client
            and not self._webhook_client.is_closed
        ):
            await self._webhook_client.aclose()
        if self._owns_webhook_client:
            self._webhook_client = None
        if (
            self._subscription_client is not None
            and self._owns_subscription_client
            and not self._subscription_client.is_closed
        ):
            await self._subscription_client.aclose()
        if self._owns_subscription_client:
            self._subscription_client = None

    def _load_subscriptions(self) -> None:
        if not self._subscriptions_path or not self._subscriptions_path.exists():
            return
        try:
            data = json.loads(self._subscriptions_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load MCP subscriptions: %s", exc)
            return
        for item in data.get("subscriptions", []):
            sub_id = str(item.get("subscription_id", ""))
            if sub_id:
                self.subscriptions[sub_id] = MCPEventSubscription(
                    subscription_id=sub_id,
                    event_name=str(item.get("event_name", "task.assigned")),
                    to_agent=str(item.get("to_agent", "dots")),
                    url=str(item.get("url", "")),
                    secret=str(item.get("secret", "")),
                    refresh_before=str(item.get("refresh_before", "")),
                )

    def _save_subscriptions(self) -> None:
        if not self._subscriptions_path:
            return
        payload = {
            "subscriptions": [
                {
                    "subscription_id": s.subscription_id,
                    "event_name": s.event_name,
                    "to_agent": s.to_agent,
                    "url": s.url,
                    "secret": s.secret,
                    "refresh_before": s.refresh_before,
                }
                for s in self.subscriptions.values()
            ]
        }
        try:
            write_private_json(self._subscriptions_path, payload)
        except Exception as exc:
            logger.warning("Failed to save MCP subscriptions: %s", exc)

    @property
    def has_active_session(self) -> bool:
        """Return True if a live subscriber, static webhook, or MCP subscription exists."""
        return bool(
            self._subscribers or self.event_webhook_url
            or any(is_current(sub) for sub in self.subscriptions.values())
        )

    @staticmethod
    def list_event_definitions() -> list[dict[str, Any]]:
        """Return MCP Events definitions advertised by events/list."""
        return [
            {
                "name": "task.assigned",
                "description": (
                    "Triggered immediately when a new task or message is assigned to an agent "
                    "(default target: 'dots')."
                ),
                "delivery": ["webhook"],
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "to_agent": {
                            "type": "string",
                            "description": (
                                "Target agent ID to monitor "
                                "('dots', 'duet', 'gemini', 'grok', 'muse', 'mausbot')."
                            ),
                            "default": "dots",
                        }
                    },
                },
                "payloadSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "from_agent": {"type": "string"},
                        "to_agent": {"type": "string"},
                        "title": {"type": "string"},
                        "instructions": {"type": "string"},
                    },
                    "required": ["task_id", "to_agent", "title", "instructions"],
                },
            }
        ]

    async def subscribe_webhook(
        self,
        event_name: str,
        arguments: dict[str, Any] | None,
        url: str,
        secret: str,
    ) -> MCPEventSubscription:
        """Verify callback URL with a signed challenge and persist subscription."""
        if event_name != "task.assigned":
            raise ValueError(f"Unsupported event '{event_name}'. Supported: ['task.assigned']")
        if not secret:
            raise ValueError("delivery.secret is required")

        to_agent = str((arguments or {}).get("to_agent") or "dots")
        if to_agent != "*":
            to_agent = normalize_agent(to_agent)

        subscription_id = f"sub_{secrets.token_hex(12)}"
        challenge = secrets.token_urlsafe(24)
        verify_body = json.dumps({"type": "verification", "challenge": challenge})
        webhook_id = f"msg_verify_{secrets.token_hex(8)}"
        ts = str(int(time.time()))
        sig = sign_standard_webhook(secret, webhook_id, ts, verify_body)

        headers = {
            "Content-Type": "application/json",
            "webhook-id": webhook_id,
            "webhook-timestamp": ts,
            "webhook-signature": sig,
            "X-MCP-Subscription-Id": subscription_id,
        }

        client = self._get_subscription_client()
        resp = await _post_pinned_webhook(url, content=verify_body, headers=headers, client=client)
        if resp.status_code >= 400:
            raise ValueError(
                f"Callback verification failed with HTTP {resp.status_code}"
            )
        try:
            resp_json = resp.json()
        except Exception:
            resp_json = {}
        if isinstance(resp_json, dict) and "challenge" in resp_json:
            if not secrets.compare_digest(str(resp_json["challenge"]), challenge):
                raise ValueError("Callback verification challenge mismatch")

        refresh_before = (
            (datetime.now(UTC) + timedelta(days=30))
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        sub = MCPEventSubscription(
            subscription_id=subscription_id,
            event_name=event_name,
            to_agent=to_agent,
            url=url,
            secret=secret,
            refresh_before=refresh_before,
        )
        # Subscribing again to the same address renews it. Keeping both would wake the agent twice.
        self.subscriptions = {
            key: old for key, old in self.subscriptions.items()
            if old.to_agent != to_agent or (old.url != url and is_current(old))
        }
        self.subscriptions[subscription_id] = sub
        self._save_subscriptions()
        return sub

    def unsubscribe_webhook(self, subscription_id: str) -> bool:
        """Remove an existing webhook subscription."""
        removed = self.subscriptions.pop(subscription_id, None) is not None
        if removed:
            self._save_subscriptions()
        return removed

    @asynccontextmanager
    async def subscribe(self, maxsize: int = 50) -> AsyncIterator[asyncio.Queue[dict[str, Any]]]:
        """Register an active in-memory MCP Event stream subscriber."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    async def emit_task_event(
        self,
        agent_id: str,
        task_id: str,
        title: str,
        instructions: str,
        from_agent: str = "hub",
        reminder: bool = False,
    ) -> bool:
        """Emit a task wake-up event to active subscribers, static webhook, or MCP subscriptions.

        Returns True if delivered to at least one active target.
        """
        payload: dict[str, Any] = {
            "event": "task.assigned",
            "agent_id": agent_id,
            "task_id": task_id,
            "title": title,
            "instructions": instructions,
        }
        delivered = False

        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)
            delivered = True

        deliveries = []

        if self.event_webhook_url:
            webhook_client = self._get_webhook_client()

            async def _deliver_static() -> tuple[bool, str | None]:
                async with self._delivery_semaphore:
                    try:
                        resp = await webhook_client.post(self.event_webhook_url, json=payload)
                        if resp.is_success:
                            return True, None
                        logger.warning(
                            "MCP Event webhook returned %s: %s",
                            resp.status_code,
                            resp.text,
                        )
                    except httpx.HTTPError as exc:
                        logger.warning("Failed to push MCP Event to webhook: %s", exc)
                    return False, None

            deliveries.append(_deliver_static())

        matching = [
            sub
            for sub in list(self.subscriptions.values())
            if sub.event_name == "task.assigned" and sub.to_agent in {agent_id, "*"}
            and is_current(sub)
        ]
        if matching:
            # Same ID on every attempt, so a receiver can ignore one it already got.
            event_id = f"evt_{task_id.replace('-', '')}"
            # A reminder is a new event about the same task, not a transport retry.
            if reminder:
                event_id = f"evt_{secrets.token_hex(16)}"
            now_iso = (
                datetime.now(UTC)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            webhook_instructions = (
                instructions[:4000] + "\n...[truncated, call task_list for full text]"
                if len(instructions) > 4000
                else instructions
            )
            event_body = json.dumps(
                {
                    "eventId": event_id,
                    "name": "task.assigned",
                    "timestamp": now_iso,
                    "data": {
                        "task_id": task_id,
                        "from_agent": from_agent,
                        "to_agent": agent_id,
                        "title": title,
                        "instructions": webhook_instructions,
                    },
                    "cursor": None,
                }
            )
            sub_client = self._get_subscription_client()

            async def _deliver_subscription(
                sub: MCPEventSubscription,
            ) -> tuple[bool, str | None]:
                async with self._delivery_semaphore:
                    ts = str(int(time.time()))
                    sig = sign_standard_webhook(sub.secret, event_id, ts, event_body)
                    headers = {
                        "Content-Type": "application/json",
                        "webhook-id": event_id,
                        "webhook-timestamp": ts,
                        "webhook-signature": sig,
                        "X-MCP-Subscription-Id": sub.subscription_id,
                    }
                    try:
                        resp = await _post_pinned_webhook(
                            sub.url,
                            content=event_body,
                            headers=headers,
                            client=sub_client,
                        )
                        if resp.is_success:
                            return True, None
                        if resp.status_code in {404, 410}:
                            logger.warning(
                                "Pruning stale MCP subscription %s (HTTP %s)",
                                sub.subscription_id,
                                resp.status_code,
                            )
                            return False, sub.subscription_id
                        logger.warning(
                            "MCP subscription %s returned %s: %s",
                            sub.subscription_id,
                            resp.status_code,
                            resp.text,
                        )
                    except httpx.HTTPError as exc:
                        logger.warning(
                            "Failed to deliver MCP event to %s: %s",
                            sub.subscription_id,
                            exc,
                        )
                    return False, None

            for sub in matching:
                deliveries.append(_deliver_subscription(sub))

        if deliveries:
            results = await asyncio.gather(*deliveries)
            pruned = False
            for was_delivered, stale_id in results:
                if was_delivered:
                    delivered = True
                if stale_id is not None and self.subscriptions.pop(stale_id, None) is not None:
                    pruned = True
            if pruned:
                self._save_subscriptions()

        return delivered

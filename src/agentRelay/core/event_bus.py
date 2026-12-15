"""Internal async pub/sub EventBus for SSE and bridge triggers."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from agentRelay.core.schemas import BusEvent

logger = logging.getLogger(__name__)

EventHandler = Callable[[BusEvent], Awaitable[None]]


class EventBus:
    """In-memory async pub/sub bus."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[BusEvent]] = set()
        self._handlers: dict[str, list[EventHandler]] = {}

    def on(self, event_type: str, handler: EventHandler) -> None:
        """Register a handler for a specific event_type (or '*' for all)."""
        self._handlers.setdefault(event_type, []).append(handler)

    @asynccontextmanager
    async def subscribe(self, maxsize: int = 100) -> AsyncIterator[asyncio.Queue[BusEvent]]:
        """Subscribe to all bus events with a bounded asyncio.Queue."""
        queue: asyncio.Queue[BusEvent] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    async def publish(self, event: BusEvent) -> None:
        """Broadcast an event to all SSE subscribers and registered handlers."""
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                logger.warning("Dropping event for full subscriber queue")

        handlers = [
            *self._handlers.get(event.event_type, []),
            *self._handlers.get("*", []),
        ]
        for handler in handlers:
            try:
                await handler(event)
            except Exception:
                logger.exception("Event handler failed for %s", event.event_type)

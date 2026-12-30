"""Public wake signal for an agent that can only poll without credentials."""

import hashlib
import logging
import time
from typing import Any

from fastapi import APIRouter, Request

router = APIRouter()
CACHE_SEC = 2.0


class _HideWakePolls(logging.Filter):
    """Polling every few seconds would fill the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/wake/muse" not in record.getMessage()


logging.getLogger("uvicorn.access").addFilter(_HideWakePolls())


@router.get("/wake/muse", include_in_schema=False)
async def muse_wake(request: Request) -> dict[str, Any]:
    """Expose a count and an opaque marker, never a task ID or its content.

    `latest` tracks chat arrivals and the set of unsent direct peer requests in the watch.
    """
    state = request.app.state
    state.muse_polled_at = time.monotonic()
    state.bridges["muse"].polled()
    cached_at, signal = getattr(state, "muse_wake", (0.0, None))
    if signal is None or time.monotonic() - cached_at >= CACHE_SEC:
        pending, latest = await state.repository.gateway_signal("muse")
        marker = hashlib.sha256(latest.encode()).hexdigest()[:16] if latest else None
        signal = {"pending": pending, "latest": marker}
        state.muse_wake = (time.monotonic(), signal)
    return signal

"""OpenBot's automatic jobs never reach Dots, which cannot answer them in time."""

from unittest.mock import AsyncMock

import pytest

from agentRelay.bridges.dots_bridge import DotsBridge
from agentRelay.core.router import DOTS_BACKGROUND
from agentRelay.core.schemas import DispatchResult

CHECK = "OpenBot finish check. You check whether an AI agent finished the user's request."


@pytest.mark.parametrize("text, source, notify, reaches_dots", [
    (CHECK, "mausbot", False, False),
    ("What is an OpenBot finish check?", "mausbot", False, True),
    (CHECK, "mausbot", True, True),
    (CHECK, "gemini", False, True),
])
async def test_only_automatic_jobs_are_refused(
    app_instance, monkeypatch, text, source, notify, reaches_dots
):
    router = app_instance.state.router
    wake = AsyncMock(side_effect=lambda task: DispatchResult(
        task_id=task.id, agent_id="dots", delivered=True, status="dispatched",
        delivery_method="test"))
    monkeypatch.setattr(DotsBridge, "wake", lambda self, task: wake(task))
    task, _ = await router.assign_task(source, "dots", text, text, notify_origin=notify)
    assert wake.await_count == reaches_dots
    assert (task.status, task.error_message) == (
        ("dispatched", None) if reaches_dots else ("failed", DOTS_BACKGROUND))
    if not reaches_dots:
        # The chat gets its answer at once instead of waiting 30 seconds.
        done = await router.wait_for_task(task.id, timeout_sec=1)
        assert done.status == "failed"
        assert not await app_instance.state.repository.deliveries()

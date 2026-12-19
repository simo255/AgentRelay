import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

spec = importlib.util.spec_from_file_location(
    "notify", Path(__file__).parents[1] / "integrations/muse/notify.py"
)
notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(notify)


async def test_incident_only_after_three_failures(tmp_path):
    state = tmp_path / "incident.json"
    send = AsyncMock(return_value=True)
    for outcome in ("success", "failure", "failure", "success", "failure", "failure"):
        await notify.handle(state, outcome, tmp_path, send)
    send.assert_not_called()
    for outcome in ("failure", "failure", "retry", "success", "success"):
        await notify.handle(state, outcome, tmp_path, send)
    assert [a.args[0] for a in send.await_args_list] == [notify.DOWN, notify.UP]
    assert not state.exists()


async def test_failed_delivery_retains_order(tmp_path):
    state = tmp_path / "incident.json"
    send = AsyncMock(side_effect=[False, True, False, True])
    for outcome in ("failure", "failure", "failure", "success", "retry"):
        await notify.handle(state, outcome, tmp_path, send)
    assert [a.args[0] for a in send.await_args_list] == [
        notify.DOWN, notify.DOWN, notify.UP, notify.UP,
    ]
    assert not state.exists()

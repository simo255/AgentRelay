"""Muse usage is cached and shown without a permanent quota service."""

import asyncio
import time

import pytest

from agentRelay.ui.monitor import quota_text

UI = ("test-ui-user", "test-admin-password")


def test_quota_line_shows_percent_plan_and_reset():
    text = quota_text({
        "percent": 82, "plan": "Muse Free", "reset": time.time() + 3 * 3600 + 10,
        "topup_label": "160 credits left",
    })
    assert text == "82% used · Muse Free · resets in 3 h · 160 credits left"


async def test_quota_refresh_is_cached(app_instance, monkeypatch):
    bridge = app_instance.state.bridges["muse"]
    bridge.session_path = "session"
    bridge.quota_bundle = "quota.cjs"
    reads = []

    async def fake():
        reads.append(1)
        return {"percent": 8, "reset": None, "plan": "Muse Free",
                "status": "SUFFICIENT", "topup": None, "topup_label": None}

    monkeypatch.setattr(bridge, "_read_quota", fake)
    await bridge.refresh_quota()
    await bridge.refresh_quota()
    assert reads == [1]
    assert bridge.quota["percent"] == 8


@pytest.mark.parametrize("path", ["/ui", "/ui/partials/exchanges"])
async def test_a_slow_quota_never_delays_the_dashboard(client, app_instance, monkeypatch, path):
    bridge = app_instance.state.bridges["muse"]
    bridge.session_path = "session"
    bridge.quota_bundle = "quota.cjs"
    reads, answer = [], asyncio.Event()

    async def stuck():
        reads.append(1)
        await answer.wait()

    monkeypatch.setattr(bridge, "_read_quota", stuck)
    async with asyncio.timeout(5):
        for _ in range(2):
            assert (await client.get(path, auth=UI)).status_code == 200
        answer.set()
        await bridge.quota_reader
        # A failed read is not repeated at every refresh of the page.
        await client.get(path, auth=UI)
        await bridge.quota_reader
    assert reads == [1]


async def test_quota_without_systemd_is_skipped(app_instance, tmp_path, monkeypatch):
    bridge = app_instance.state.bridges["muse"]
    bundle, session = tmp_path / "quota.cjs", tmp_path / "session"
    bundle.write_text("", encoding="utf-8")
    session.write_text("vm_id=a\ncookie=b\n", encoding="utf-8")
    bridge.quota_bundle, bridge.session_path = str(bundle), str(session)

    async def missing(*_, **__):
        raise FileNotFoundError(2, "No such file")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
    await bridge.refresh_quota()
    assert bridge.quota is None

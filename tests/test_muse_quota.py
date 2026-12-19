"""Muse usage is cached and shown without a permanent quota service."""

import time

from agentRelay.ui.monitor import quota_text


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

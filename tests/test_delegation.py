"""Delegation through the per-turn channel: one native send per request, whatever is lost."""

import asyncio
import json
import sys

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from test_roster import pair, prepare, registered  # noqa: F401

from agentRelay.acp import native, roster

RECEIPT = {
    "bot_id": "codex",
    "name": "Codex",
    "outcome": "queued",
    "assignment_id": "as_1",
    "detail": "",
}


async def serve_one(b, r, w, op, args, result):
    assert await roster.receive(r) == prepare(b, op, args)
    await roster.send(w, {"ready": b.turn})
    assert await roster.receive(r) == {"execute": b.turn}
    await roster.send(w, {"turn": b.turn, "result": result})


async def silent(r):
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(r.read(1), 0.2)


async def test_same_request_is_sent_once_then_status_reads_fresh(pair):  # noqa: F811
    _, bundle, _, connect = pair
    a, r, w = await registered(connect, True)
    send = bundle.mausbot_coordinate
    args = {"bot_ids": ["codex"], "message": "Review it", "consult": True}

    def ask():
        return send(a.task, a.turn, ["codex"], "Review it", consult=True)

    first, again, _ = await asyncio.gather(
        ask(), ask(), serve_one(a, r, w, "coordinate", args, {"receipts": [RECEIPT]})
    )
    assert first == again == await ask()
    assert first["receipts"] == [RECEIPT] and first["scope"] == "group"
    assert "task_submit" in first["next_action"]
    await silent(r)
    for text in ("working", "done"):
        status, _ = await asyncio.gather(
            bundle.mausbot_assignment_status(a.task, a.turn, "as_1"),
            serve_one(a, r, w, "status", {"id": "as_1"}, {"status": text}),
        )
        assert status["status"] == text


async def test_lost_http_request_joins_the_running_send(pair):  # noqa: F811
    _, bundle, _, connect = pair
    a, r, w = await registered(connect)
    args = {"bot_ids": ["codex"], "message": "Go"}
    lost = asyncio.create_task(bundle.mausbot_coordinate(a.task, a.turn, ["codex"], "Go"))
    assert await roster.receive(r) == prepare(a, "coordinate", args)
    lost.cancel()
    with pytest.raises(asyncio.CancelledError):
        await lost
    retry = asyncio.create_task(bundle.mausbot_coordinate(a.task, a.turn, ["codex"], "Go"))
    await roster.send(w, {"ready": a.turn})
    assert await roster.receive(r) == {"execute": a.turn}
    await roster.send(w, {"turn": a.turn, "result": {"receipts": [RECEIPT]}})
    assert (await retry)["receipts"] == [RECEIPT]
    await silent(r)


async def test_disconnect_after_send_is_reported_as_uncertain(pair):  # noqa: F811
    _, bundle, _, connect = pair
    a, r, w = await registered(connect)
    call = asyncio.create_task(bundle.mausbot_coordinate(a.task, a.turn, ["codex"], "Go"))
    await roster.receive(r)
    await roster.send(w, {"ready": a.turn})
    await roster.receive(r)
    w.close()
    with pytest.raises(ToolError, match="Do NOT send it again"):
        await call
    _, r, _ = await connect(binding=a)
    assert await r.read() == b""
    with pytest.raises(ToolError):
        await bundle.mausbot_coordinate(a.task, a.turn, ["codex"], "Go")


async def test_cancel_before_execution_sends_nothing(pair):  # noqa: F811
    router, bundle, _, connect = pair
    a, r, w = await registered(connect)
    call = asyncio.create_task(bundle.mausbot_coordinate(a.task, a.turn, ["codex"], "Go"))
    await roster.receive(r)
    await router.cancel_task(a.task)
    b, rb, _ = await registered(connect)
    await roster.send(w, {"ready": a.turn})
    with pytest.raises(ToolError, match="No matching live"):
        await call
    assert await r.read() == b""
    with pytest.raises(ToolError):
        await bundle.mausbot_coordinate(b.task, a.turn, ["codex"], "Go")
    await silent(rb)


async def test_refusal_keeps_turn_usable_and_limits_apply(pair):  # noqa: F811
    _, bundle, _, connect = pair
    a, r, w = await registered(connect)

    async def refuse():
        await roster.receive(r)
        await roster.send(w, {"refused": a.turn, "error": "Unknown bot ID"})

    for n in range(roster.MAX_DELEGATIONS):
        out, _ = await asyncio.gather(
            bundle.mausbot_coordinate(a.task, a.turn, ["nope"], f"Go {n}"), refuse()
        )
        assert out["error"] == "Unknown bot ID" and "Nothing was delivered" in out["next_action"]
    with pytest.raises(ToolError, match="Too many"):
        await bundle.mausbot_coordinate(a.task, a.turn, ["nope"], "One more")
    for ids, message in (([], "x"), (["a", "a"], "x"), (["@Maus Bot"], "x"), (["a"], " ")):
        with pytest.raises(ToolError):
            await bundle.mausbot_coordinate(a.task, a.turn, ids, message)


PROXY = r"""
import json, os, pathlib
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
m = MCPServer(name="fixture")
log = pathlib.Path(os.environ["OMB_LOG"])
@m.tool()
def list_bots() -> str:
    return "Bots you can reach:\n- MausBot [id: one, model: x]\n- MausBot [id: two, model: y]"
@m.tool()
def coordinate_bots(bot_ids: list[str], message: str) -> str:
    with log.open("a") as f: f.write(json.dumps([bot_ids, message]) + "\n")
    if message == "loop": raise ToolError("refused " + os.environ["OMB_COMMS_TOKEN"])
    return json.dumps({"receipts": [{"botId": bot_ids[0], "botName": "MausBot",
        "outcome": "queued", "detail": "ok", "requestId": "as_9", "threadId": "hidden"}]})
@m.tool()
def assignment_status(id: str = "") -> str:
    return "Assignment as_9 done. " + os.environ["OMB_COMMS_TOKEN"]
m.run()
"""


async def test_gateway_targets_exact_ids_and_never_leaks_the_token(
    pair, tmp_path, monkeypatch  # noqa: F811
):
    """Real stdio MCP child behind the gateway half, against the real server half."""
    _, bundle, broker, connect = pair
    (tmp_path / "data").mkdir()
    (tmp_path / "data/bots.json").write_text(
        json.dumps([{"id": "one", "name": "MausBot"}, {"id": "two", "name": "MausBot"}])
    )
    (tmp_path / "proxy.py").write_text(PROXY)
    monkeypatch.setattr(native, "ROOT", tmp_path)
    log = tmp_path / "log"
    gateway = native.Native(
        "ivy", "private", False, sys.executable, str(tmp_path / "proxy.py"),
        {"OMB_COMMS_TOKEN": "fixture-token", "OMB_LOG": str(log)},
    )
    b, r, w = await registered(connect)
    live = [True]
    listener = asyncio.create_task(gateway.serve(r, w, b, lambda: live[0]))
    call = bundle.mausbot_coordinate

    assert "Unknown bot ID" in (await call(b.task, b.turn, ["MausBot"], "hello"))["error"]
    assert not log.exists()
    ok = await call(b.task, b.turn, ["two"], "hello")
    assert ok["receipts"][0]["assignment_id"] == "as_9" and "hidden" not in json.dumps(ok)
    assert ok == await call(b.task, b.turn, ["two"], "hello")
    failed = await call(b.task, b.turn, ["one"], "loop")
    status = await bundle.mausbot_assignment_status(b.task, b.turn)
    assert "fixture-token" not in json.dumps([ok, failed, status])
    assert "refused" in failed["error"] and "as_9" in status["status"]
    assert [json.loads(x) for x in log.read_text().splitlines()] == [
        [["two"], "hello"], [["one"], "loop"],
    ]
    live[0] = False
    with pytest.raises(ToolError):
        await call(b.task, b.turn, ["two"], "late")
    assert len(log.read_text().splitlines()) == 2
    await listener


def test_mausbot_group_prompt_prefixes_rooms_and_skips_background():
    from agentRelay.acp.sessions import ACPSession
    from agentRelay.core.clean import is_background

    adapter = native.MausBotApp()
    room_tools = native.Native("ivy", "room-1", True, "node", "proxy.js", {"OMB_COMMS_TOKEN": "t"})
    priv_tools = native.Native("ivy", "dm-1", False, "node", "proxy.js", {"OMB_COMMS_TOKEN": "t"})
    session = ACPSession("s", "dots")

    prefixed = adapter.group_prompt("Hello room", session, room_tools)
    assert prefixed is not None and prefixed.startswith("[Group ") and prefixed.endswith(
        "]\nHello room"
    )
    assert adapter.group_prompt("Hello dm", session, priv_tools) is None

    bg = "You are the EXTRACT step of a memory system for OpenMausBot."
    assert adapter.group_prompt(bg, session, room_tools) is None
    assert is_background(bg)


async def test_native_group_history_scoping_and_bounds(pair):  # noqa: F811
    router, bundle, _, connect = pair
    gateway = native.Native(
        "ivy", "room", True, sys.executable, "proxy.py", {"OMB_COMMS_TOKEN": "t"}
    )
    history = [{"role": "user" if i % 2 == 0 else "assistant", "text": f"{i}" * 900}
               for i in range(8)]

    # Private scope refuses group_history.
    priv, rp, wp = await connect(room=False)
    assert await roster.receive(rp) == {"registered": priv.turn}
    priv_listener = asyncio.create_task(gateway.serve(rp, wp, priv, lambda: True, history))
    with pytest.raises(ToolError):
        await bundle.group_history(priv.task, priv.turn)
    wp.close()
    await priv_listener

    # Room scope returns up to 6 entries (<=800 chars, oldest-first), caches per turn,
    # rejects bad turn_id, and rejects after task completion.
    b, r, w = await registered(connect, room=True)
    listener = asyncio.create_task(gateway.serve(r, w, b, lambda: True, history))
    with pytest.raises(ToolError):
        await bundle.group_history(b.task, "wrong-turn")
    got = await bundle.group_history(b.task, b.turn)
    assert [m["text"] for m in got["messages"]] == [f"{i}" * 800 for i in range(2, 8)]
    assert await bundle.group_history(b.task, b.turn) == got
    await router.submit_task(b.task, "dots", "done")
    with pytest.raises(ToolError):
        await bundle.group_history(b.task, b.turn)
    w.close()
    await listener

    # Inactive room turn refuses group_history before any cached call.
    b2, r2, w2 = await registered(connect, room=True)
    listener2 = asyncio.create_task(gateway.serve(r2, w2, b2, lambda: False, history))
    with pytest.raises(ToolError):
        await bundle.group_history(b2.task, b2.turn)
    await listener2

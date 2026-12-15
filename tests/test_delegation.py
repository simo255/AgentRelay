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

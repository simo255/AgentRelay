"""Read-only roster tests with isolated, synthetic native tool responses."""

import asyncio
import json
import time
from dataclasses import asdict, replace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agentRelay.acp import native, roster
from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.auth import AuthenticatedPrincipal, current_principal
from agentRelay.mcp_server.server import create_mcp_server


@pytest.fixture
async def pair(app_instance, monkeypatch):
    router = app_instance.state.router
    broker = roster.RosterBroker(router, {"dots": "ivy", "muse": "meta"})
    bundle = create_mcp_server(router, broker)
    # Windows lacks asyncio Unix transports. Exercise the same framing over loopback.
    monkeypatch.setattr(roster, "same_user", lambda _: True)
    server = await asyncio.start_server(broker.accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    connections = []

    async def connect(room=False, binding=None):
        if not binding:
            task, _ = await router.assign_task(
                "mausbot", "dots", "q", "q", wake_target=False, notify_origin=False
            )
            binding = roster.Binding(
                task.id,
                "turn-" + task.id,
                "ivy",
                "dots",
                "sid",
                "room" if room else "private",
                room,
                time.monotonic() + 30,
            )
        r, w = await asyncio.open_connection("127.0.0.1", port)
        connections.append(w)
        await roster.send(w, asdict(binding))
        return binding, r, w

    tok = current_principal.set(AuthenticatedPrincipal("dots"))
    async with server:
        try:
            yield router, bundle, broker, connect
        finally:
            current_principal.reset(tok)
            for w in connections:
                w.close()
            for ch in broker.channels.values():
                ch.writer.close()


async def registered(connect, room=False):
    b, r, w = await connect(room)
    assert await roster.receive(r) == {"registered": b.turn}
    return b, r, w


def prepare(b, op="list_bots", args=None):
    return {"prepare": asdict(b), "op": op, "args": args or {}}


async def answer(b, r, w):
    assert await roster.receive(r) == prepare(b)
    await roster.send(w, {"ready": b.turn})
    assert await roster.receive(r) == {"execute": b.turn}
    await roster.send(
        w,
        {
            "turn": b.turn,
            "result": {"bots": [{"name": b.thread, "id": "123", "description": "no forward"}]},
        },
    )


async def test_parallel_and_replay(pair):
    router, bundle, broker, connect = pair
    a, b = await registered(connect), await registered(connect, True)
    call = bundle.mausbot_list_bots
    with pytest.raises(ToolError):
        await call(a[0].task, b[0].turn)
    tok = current_principal.set(AuthenticatedPrincipal("duet"))
    with pytest.raises(ToolError):
        await call(b[0].task, b[0].turn)
    current_principal.reset(tok)
    items = await bundle.task_list("dots")
    assert {i["mausbot"]["scope"] for i in items} == {"private", "group"}
    x, y, z, *_ = await asyncio.wait_for(
        asyncio.gather(
            call(a[0].task, a[0].turn),
            call(b[0].task, b[0].turn),
            call(a[0].task, a[0].turn),
            answer(*a),
            answer(*b),
        ),
        3,
    )
    assert x == z and x["scope"] == "private"
    assert x["bots"] == [{"id": "123", "name": "private"}]
    assert x["task_id"] == a[0].task and "task_submit" in x["next_action"]
    assert y["bots"][0]["name"] == "room"
    await router.submit_task(a[0].task, "dots", "ok")
    with pytest.raises(ToolError):
        await call(a[0].task, a[0].turn)


@pytest.mark.parametrize("finish", ["cancel", "complete"])
async def test_completion_during_transfer_same_session(pair, finish):
    router, bundle, broker, connect = pair
    a, r, w = await registered(connect)
    call = bundle.mausbot_list_bots
    inflight = asyncio.create_task(call(a.task, a.turn))
    assert await roster.receive(r) == prepare(a)
    if finish == "complete":
        await router.submit_task(a.task, "dots", "done")
    else:
        await router.cancel_task(a.task)
    b = await registered(connect)
    await roster.send(w, {"ready": a.turn})
    with pytest.raises(ToolError):
        await inflight
    assert await r.read() == b""
    for key in (a.task, b[0].task):
        with pytest.raises(ToolError):
            await call(key, a.turn)
    await asyncio.gather(call(b[0].task, b[0].turn), answer(*b))


async def test_disconnect_no_reexecution_and_expiry(pair):
    _, bundle, broker, connect = pair
    a, r, w = await registered(connect)
    call = bundle.mausbot_list_bots
    task = asyncio.create_task(call(a.task, a.turn))
    await roster.receive(r)
    await roster.send(w, {"ready": a.turn})
    assert await roster.receive(r) == {"execute": a.turn}
    w.close()
    with pytest.raises(ToolError):
        await task
    _, r, _ = await connect(binding=a)
    assert await r.read() == b""
    with pytest.raises(ToolError):
        await call(a.task, a.turn)
    b, _, _ = await registered(connect)
    broker.channels[b.task].binding = replace(b, deadline=time.monotonic() - 1)
    with pytest.raises(ToolError):
        await call(b.task, b.turn)


async def test_lock_on_restore_and_no_secret(client, tmp_path, monkeypatch):
    sent = []

    async def write(m):
        sent.append(m)

    path = tmp_path / "state.json"
    store = ACPSessionStore(path)
    gw = ACPGateway(
        "http://testserver",
        "",
        bot_id="ivy",
        socket_path="sock",
        session_store=store,
        write_line=write,
    )
    monkeypatch.setattr(native, "ROOT", tmp_path)
    env = dict(
        OMB_BOT_ID="ivy",
        OMB_COMMS_TOKEN="private_value",
        OMB_THREAD_ID="thread",
        OMB_ROOM="1",
        OMB_HARNESS_URL="http://127.0.0.1:8799",
    )
    server = {
        "name": "agents",
        "command": str(tmp_path / "node/bin/node"),
        "args": [
            str(tmp_path / "current/node_modules/openmausbot/dist-server/drivers/agents-proxy.js")
        ],
        "env": [{"name": k, "value": v} for k, v in env.items()],
    }

    async def msg(method, **params):
        await gw.handle_message({"method": "session/" + method, "params": params, "id": 1}, client)

    await msg("new", mcpServers=[server])
    sid = sent[-1]["result"]["sessionId"]
    assert gw.native[sid].room
    await msg("set_model", sessionId=sid, modelId="duet")
    assert "error" in sent[-1] and store.get(sid).target_agent == "dots"
    await msg("load", sessionId=store.create("duet").session_id, mcpServers=[server])
    assert "error" in sent[-1]
    await msg("resume", sessionId=sid, mcpServers=[server])
    assert gw.native[sid].thread == "thread"
    await msg("load", sessionId=sid, mcpServers=[])
    assert sid not in gw.native
    persisted = "".join(p.read_text(encoding="utf-8") for p in store.sessions_dir.glob("*.json"))
    assert persisted and "private_value" not in persisted + json.dumps(sent)
    assert native.Native.discover([server], "different") is None


def test_two_gateway_session_stores(tmp_path):
    path = tmp_path / "acp.json"
    a, b = ACPSessionStore(path), ACPSessionStore(path)
    x, y = a.create("dots"), b.create("dots")
    x.append_turn("question", "result")
    a.save()
    saved = ACPSessionStore(path)
    assert saved.get(x.session_id).history and saved.get(y.session_id)


@pytest.mark.parametrize("room", [True, False])
async def test_same_thread_reply_on_event_and_task_list(pair, room):
    from agentRelay.bridges.dots_bridge import DotsBridge
    from agentRelay.mcp_server.events import MCPEventManager

    router, bundle, broker, connect = pair
    b, _, _ = await registered(connect, room)
    task = await router.repository.get_task(b.task)
    manager = MCPEventManager()
    bridge = DotsBridge(manager)
    bridge.live_scope = broker.live_scope
    async with manager.subscribe() as queue:
        await bridge.wake(task)
        event = queue.get_nowait()
        (item,) = await bundle.task_list("dots")
        route = item["reply_required"]
        assert route not in event["instructions"] and "reply_required" in event["instructions"]
        assert ("a group " if room else "a private ") in route and len(route) < 600
        assert ("without @" in route) is room
        assert "task_submit" in route and "without asking for confirmation" in route
        assert task.id in event["instructions"]
        assert item["task"]["instructions"] == task.instructions
        assert b.turn not in event["instructions"]
        await bridge.wake(task.model_copy(update={"id": "unbound"}))
        assert queue.get_nowait()["instructions"] == task.instructions


async def test_muse_uses_only_its_own_bot_and_turn(pair):
    router, bundle, broker, connect = pair
    dots, _, _ = await registered(connect)
    task, _ = await router.assign_task(
        "mausbot", "muse", "q", "q", wake_target=False, notify_origin=False
    )
    binding = replace(dots, task=task.id, turn="turn-muse", bot="meta", agent="muse")
    # Neither agent can register with the other one's bot or task.
    for wrong in ({"bot": "ivy"}, {"agent": "dots"}, {"agent": "dots", "bot": "ivy"},
                  {"agent": "duet"}, {"task": dots.task}):
        _, r, _ = await connect(binding=replace(binding, **wrong))
        assert await r.read() == b""
    _, r, w = await connect(binding=binding)
    assert await roster.receive(r) == {"registered": "turn-muse"}

    with pytest.raises(ToolError):  # still authenticated as Dots
        await bundle.mausbot_list_bots(task.id, "turn-muse")
    token = current_principal.set(AuthenticatedPrincipal("muse"))
    try:
        (item,) = await bundle.task_list("muse")
        assert item["mausbot"] == {"turn_id": "turn-muse", "scope": "private"}
        route = item["reply_required"]
        assert "Muse" in route and "Dots" not in route and len(route) < 520
        out, _ = await asyncio.gather(
            bundle.mausbot_list_bots(task.id, "turn-muse"), answer(binding, r, w)
        )
        assert "agent_id='muse'" in out["next_action"]
        with pytest.raises(ToolError):
            await bundle.mausbot_list_bots(dots.task, dots.turn)
    finally:
        current_principal.reset(token)


async def test_muse_gateway_is_locked_to_muse(client):
    sent = []

    async def write(m):
        sent.append(m)

    gw = ACPGateway("http://testserver", "", "muse", bot_id="meta", socket_path="s",
                    write_line=write)
    await gw.handle_message({"method": "session/new", "id": 1}, client)
    sid = sent[-1]["result"]["sessionId"]
    for target, refused in (("dots", True), ("muse", False)):
        await gw.handle_message({"method": "session/set_model", "id": 2,
                                 "params": {"sessionId": sid, "modelId": target}}, client)
        assert ("error" in sent[-1]) is refused
    assert gw.store.get(sid).target_agent == "muse"


async def test_task_ops_do_not_stall_during_execute_ipc(pair):
    router, _, broker, connect = pair

    async def start_execute_ipc(op="list_bots", args=None):
        b, r, w = await registered(connect)
        if op == "coordinate":
            inflight = asyncio.create_task(broker.coordinate(b.task, b.turn, args or {}))
        else:
            inflight = asyncio.create_task(broker.list_bots(b.task, b.turn))
        assert await roster.receive(r) == prepare(b, op, args)
        await roster.send(w, {"ready": b.turn})
        assert await roster.receive(r) == {"execute": b.turn}
        return b, r, w, inflight

    # 1. steer_task and report_progress complete while execute IPC reply is still held open.
    b, r, w, inflight = await start_execute_ipc()
    release_reply = asyncio.Event()

    async def gated_reply():
        await release_reply.wait()
        await roster.send(
            w,
            {
                "turn": b.turn,
                "result": {"bots": [{"name": b.thread, "id": "123", "description": "no forward"}]},
            },
        )

    replier = asyncio.create_task(gated_reply())
    try:
        steered = await asyncio.wait_for(router.steer_task(b.task, "follow up"), timeout=1.0)
        assert steered is True
        assert not inflight.done()

        reported = await asyncio.wait_for(
            router.report_progress(b.task, "dots", "working"), timeout=1.0
        )
        assert reported is True
        assert not inflight.done()

        release_reply.set()
        result = await asyncio.wait_for(inflight, timeout=1.0)
        assert result["bots"] == [{"id": "123", "name": "private"}]
    finally:
        release_reply.set()
        await replier

    # 2. cancel_task and submit_task complete while execute IPC reply is still held open, and
    #    the in-flight execute call fails post-IPC validate(), closes the channel, and raises
    #    PermissionError (DENIED for non-coordinate, UNCERTAIN for coordinate).
    cases = [
        ("cancel", "list_bots", {}, {"bots": []}, roster.DENIED),
        ("submit", "list_bots", {}, {"bots": []}, roster.DENIED),
        (
            "cancel",
            "coordinate",
            {"bot_ids": ["codex"], "message": "Go"},
            {"receipts": []},
            roster.UNCERTAIN,
        ),
        (
            "submit",
            "coordinate",
            {"bot_ids": ["codex"], "message": "Go"},
            {"receipts": []},
            roster.UNCERTAIN,
        ),
    ]
    for action, op, args, payload, expected_msg in cases:
        b, r, w, inflight = await start_execute_ipc(op, args)
        if action == "cancel":
            await asyncio.wait_for(router.cancel_task(b.task), timeout=1.0)
        else:
            await asyncio.wait_for(router.submit_task(b.task, "dots", "done"), timeout=1.0)
        assert not inflight.done()

        await roster.send(w, {"turn": b.turn, "result": payload})
        with pytest.raises(PermissionError) as exc_info:
            await asyncio.wait_for(inflight, timeout=1.0)
        assert str(exc_info.value) == expected_msg
        assert await asyncio.wait_for(r.read(), timeout=1.0) == b""


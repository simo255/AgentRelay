"""One local channel per ACP turn to its native tools. No OMB credentials on IPC."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import socket
import stat
import struct
import time
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agentRelay.core.agents import BOT_ID_SETTINGS

if TYPE_CHECKING:
    from agentRelay.core.router import AgentRouter

logger = logging.getLogger(__name__)
# Bot ID set by the server for turns that arrive by WebSocket, never by a client.
REMOTE = "remote"
DENIED = "No matching live chat turn"
UNCERTAIN = (
    "The delegation may already have been sent. Do NOT send it again. Tell the user to check "
    "the original chat for it."
)
CALL_TIMEOUT_SEC = 30
MAX_CALLS = 12
MAX_DELEGATIONS = 4
MAX_TURN_SEC = 86400
ACTIVE = {"queued", "dispatched", "in_progress"}


@dataclass(frozen=True)
class Binding:
    task: str
    turn: str
    bot: str
    agent: str
    session: str
    thread: str
    room: bool
    deadline: float

    def valid(self, bot: str) -> bool:
        return (
            bool(bot)
            and self.bot == bot
            and self.agent in BOT_ID_SETTINGS
            and type(self.room) is bool
            and all(
                isinstance(v, str) and 0 < len(v) <= 128
                for v in (self.task, self.turn, self.bot, self.session, self.thread)
            )
            and math.isfinite(self.deadline)
            and self.deadline > time.monotonic()
        )


def same_user(writer: asyncio.StreamWriter) -> bool:
    peer = writer.get_extra_info("socket")
    creds = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("3i", creds)[1] == os.geteuid()


async def send(writer: asyncio.StreamWriter, obj: dict) -> None:
    writer.write(json.dumps(obj, ensure_ascii=False, allow_nan=False).encode() + b"\n")
    await writer.drain()


async def receive(reader: asyncio.StreamReader) -> dict:
    data = json.loads(await reader.readuntil(b"\n"))
    if not isinstance(data, dict):
        raise ValueError(DENIED)
    return data


def eligible(task: Any, agent: str) -> bool:
    return bool(
        task
        and task.from_agent == "mausbot"
        and task.to_agent == agent
        and not task.notify_origin
        and task.status in ACTIVE
    )


class SocketWriter:
    """Give a WebSocket the few writer methods a channel uses."""

    def __init__(self, websocket: Any) -> None:
        self.websocket = websocket
        self.closing = False
        self.pending: list[str] = []

    def write(self, data: bytes) -> None:
        self.pending.append(data.decode().rstrip("\n"))

    async def drain(self) -> None:
        pending, self.pending = self.pending, []
        for text in pending:
            await self.websocket.send_text(text)

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        self.closing = True


@dataclass
class Channel:
    binding: Binding
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter | SocketWriter
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    calls: dict[str, asyncio.Task] = field(default_factory=dict)

    def live(self) -> bool:
        return (
            not self.writer.is_closing()
            and not self.reader.at_eof()
            and self.binding.deadline > time.monotonic()
        )

    def delegated(self) -> bool:
        """True once a message has reached at least one other bot in this turn."""
        return any(
            key.startswith("coordinate:") and call.done() and not call.cancelled()
            and not call.exception()
            and any(r["outcome"] not in {"failed", "uncertain"}
                    for r in call.result().get("receipts", []))
            for key, call in self.calls.items()
        )


class RosterBroker:
    def __init__(self, router: AgentRouter, bots: dict[str, str]):
        self.router = router
        self.bots = bots
        self.channels: dict[str, Channel] = {}
        self.seen: dict[str, float] = {}

    @asynccontextmanager
    async def listen(self, path: str):
        if not path or not any(self.bots.values()):
            yield
            return
        address = Path(path)
        address.parent.mkdir(mode=0o700, exist_ok=True)
        info = address.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("Roster socket requires an owner-only directory")
        server = await asyncio.start_unix_server(self.accept, path=path)
        try:
            async with server:
                yield
        finally:
            for ch in list(self.channels.values()):
                ch.writer.close()
            address.unlink(missing_ok=True)

    async def accept(self, reader, writer):
        try:
            if not same_user(writer):
                return
            b = Binding(**await asyncio.wait_for(receive(reader), 3))
            if b.valid(self.bots.get(b.agent, "")):
                await self.hold(b, reader, writer)
        except (OSError, TypeError, ValueError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def accept_remote(self, reader, writer) -> None:
        """Register a turn of an app on another computer, after the admin token was checked."""
        try:
            hello = await asyncio.wait_for(receive(reader), 3)
            seconds = min(float(hello["seconds"]), MAX_TURN_SEC)
            # Older gateways only register private sessions.
            room = hello.get("room", False)
            thread = hello["thread"] if room else hello["session"]
            # Clocks of two computers differ, so the deadline is set here.
            b = Binding(
                hello["task"], uuid4().hex, REMOTE, hello["agent"], hello["session"],
                thread, room, time.monotonic() + seconds,
            )
            if b.valid(REMOTE):
                await self.hold(b, reader, writer)
        except (OSError, KeyError, TypeError, ValueError, TimeoutError,
                asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    def allowed(self, b: Binding) -> bool:
        return b.valid(REMOTE if b.bot == REMOTE else self.bots.get(b.agent, ""))

    async def hold(self, b: Binding, reader, writer) -> None:
        """Keep the channel of one turn until either side closes it."""
        channel = None
        try:
            task = await self.router.repository.get_task(b.task)
            if not eligible(task, b.agent) or task.status != "queued":
                return
            now = time.monotonic()
            self.seen = {k: v for k, v in self.seen.items() if v > now}
            if b.task in self.seen or b.task in self.channels:
                return
            channel = Channel(b, reader, writer)
            self.seen[b.task] = b.deadline
            self.channels[b.task] = channel
            await send(writer, {"registered": b.turn})
            logger.info(
                "Roster registered agent=%s scope=%s", b.agent, "group" if b.room else "private"
            )
            # A passive peer FIN only feeds EOF to StreamReader, not wait_closed.
            while channel.live():
                await asyncio.sleep(0.5)
        finally:
            if channel and self.channels.get(channel.binding.task) is channel:
                del self.channels[channel.binding.task]

    def live_scope(self, task_id: str) -> str | None:
        ch = self.channels.get(task_id)
        if ch and ch.live():
            return "group" if ch.binding.room else "private"
        return None

    def context(self, task_id: str) -> dict | None:
        # The gateway imports this module too and must not load the web server.
        from agentRelay.auth import current_principal

        p = current_principal.get()
        ch = self.channels.get(task_id)
        if not p or not ch or p.agent_id != ch.binding.agent or not ch.live():
            return None
        return {"turn_id": ch.binding.turn, "scope": "group" if ch.binding.room else "private"}

    async def validate(self, ch: Channel):
        b = ch.binding
        task = await self.router.repository.get_task(b.task)
        if (
            not eligible(task, b.agent)
            or not self.allowed(b)
            or not ch.live()
            or self.channels.get(b.task) is not ch
        ):
            raise PermissionError(DENIED)

    async def _call(
        self, task_id: str, turn_id: str, op: str, args: dict, *, cache: bool = True
    ) -> tuple[str, dict]:
        ctx = self.context(task_id)
        if not ctx or ctx["turn_id"] != turn_id:
            raise PermissionError(DENIED)
        ch = self.channels[task_id]
        await self.validate(ch)
        key = f"{op}:{json.dumps(args, sort_keys=True)}" if cache else f"{op}#{len(ch.calls)}"
        call = ch.calls.get(key)
        if call is None:
            if len(ch.calls) >= MAX_CALLS or (
                op == "coordinate"
                and sum(k.startswith("coordinate:") for k in ch.calls) >= MAX_DELEGATIONS
            ):
                raise PermissionError("Too many bot calls in this turn. Finish it now.")
            # A lost HTTP request must not cancel or repeat the native call: the same
            # request joins the running one and reads the same outcome.
            call = ch.calls[key] = asyncio.create_task(self._execute(ch, op, args))
            call.add_done_callback(lambda t: t.cancelled() or t.exception())
        return ctx["scope"], await asyncio.shield(call)

    async def _execute(self, ch: Channel, op: str, args: dict) -> dict:
        turn = ch.binding.turn
        scope = "group" if ch.binding.room else "private"
        started = False
        async with ch.lock:
            try:
                async with asyncio.timeout(CALL_TIMEOUT_SEC):
                    await send(ch.writer, {"prepare": asdict(ch.binding), "op": op, "args": args})
                    ready = await receive(ch.reader)
                    if ready.get("refused") == turn:
                        return {"error": str(ready.get("error"))}
                    if ready != {"ready": turn}:
                        raise PermissionError(DENIED)
                    # Serialize authorization checks with submit/cancel, not remote IPC.
                    async with self.router._get_task_lock(ch.binding.task):
                        await self.validate(ch)
                    started = True
                    await send(ch.writer, {"execute": turn})
                    reply = await receive(ch.reader)
                    async with self.router._get_task_lock(ch.binding.task):
                        await self.validate(ch)
                    if reply.get("turn") != turn or not isinstance(reply.get("result"), dict):
                        raise PermissionError(DENIED)
                    logger.info("Native %s scope=%s", op, scope)
                    return reply["result"]
            except Exception:
                ch.writer.close()
                logger.warning("Native %s unavailable scope=%s", op, scope)
                if started and op == "coordinate":
                    raise PermissionError(UNCERTAIN) from None
                raise PermissionError(DENIED) from None

    async def list_bots(self, task_id: str, turn_id: str) -> dict:
        scope, result = await self._call(task_id, turn_id, "list_bots", {})
        if "error" in result:
            raise PermissionError(DENIED)
        bots = [{"id": x["id"], "name": x["name"]} for x in result["bots"]]
        return {"scope": scope, "bots": bots}

    async def history(self, task_id: str, turn_id: str) -> list[dict]:
        ctx = self.context(task_id)
        if not ctx or ctx["scope"] != "group" or ctx["turn_id"] != turn_id:
            raise PermissionError(DENIED)
        scope, result = await self._call(task_id, turn_id, "history", {})
        if scope != "group" or "messages" not in result:
            raise PermissionError(DENIED)
        return result["messages"]

    async def coordinate(self, task_id: str, turn_id: str, args: dict) -> dict:
        scope, result = await self._call(task_id, turn_id, "coordinate", args)
        return {"scope": scope, **result}

    async def assignment_status(self, task_id: str, turn_id: str, assignment_id: str) -> dict:
        args = {"id": assignment_id} if assignment_id else {}
        scope, result = await self._call(task_id, turn_id, "status", args, cache=False)
        return {"scope": scope, **result}

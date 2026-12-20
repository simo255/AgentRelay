"""Gateway-only MausBot runtime. Never persist native credentials or raw MCP output."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import ClassVar
from uuid import uuid4

from agentRelay.acp.base import Access, ChatAppAdapter, Turn
from agentRelay.acp.context import group_label, recent
from agentRelay.acp.roster import Binding, receive, same_user, send

ROOT = Path.home() / ".openmausbot-server"
TOOLS = {
    "list_bots": "list_bots",
    "coordinate": "coordinate_bots",
    "status": "assignment_status",
}

_TIME_MARKER = re.compile(
    r"Current time when this message was sent:[^\n]*\r?\n+",
    re.IGNORECASE,
)
# Passages of other conversations. OpenMausBot removes both markers from the passages themselves.
_RECALL = re.compile(
    r"Recalled for this message\b.*?\[end of recalled passages[^\]\n]*\]\s*", re.DOTALL
)


def _strip_preamble(text: str) -> str:
    """Strip OpenMausBot's internal system prompt preamble when present."""
    stripped = text.strip()
    if "Current time when this message was sent:" not in stripped:
        return stripped
    matches = list(_TIME_MARKER.finditer(stripped))
    if not matches:
        return stripped
    last_match = matches[-1]
    prefix = stripped[: last_match.start()]
    if "OpenMausBot" in prefix or prefix.lstrip().startswith("You are "):
        remainder = stripped[last_match.end() :].strip()
        if remainder:
            return remainder
    return stripped


@dataclass(frozen=True)
class Native:
    attach_timeout: ClassVar[float] = 2

    socket: str = field(kw_only=True, default="", repr=False)
    bot: str
    thread: str
    room: bool
    node: str
    proxy: str
    env: dict[str, str] = field(repr=False)

    @classmethod
    def discover(cls, servers: list, bot: str, socket: str = "") -> Native | None:
        if not bot:
            return None
        try:
            (s,) = [s for s in servers if s["name"] == "agents"]
            env = {x["name"]: x["value"] for x in s["env"] if x["name"].startswith("OMB_")}
            proxy = ROOT / "current/node_modules/openmausbot/dist-server/drivers/agents-proxy.js"
            node = Path(s["command"]).resolve()
            (arg,) = s["args"]
            if (
                not node.is_relative_to((ROOT / "node").resolve())
                or node.name != "node"
                or Path(arg).resolve() != proxy.resolve()
                or env["OMB_BOT_ID"] != bot
                or not env["OMB_COMMS_TOKEN"]
                or env["OMB_HARNESS_URL"] != "http://127.0.0.1:8799"
                or env["OMB_ROOM"] not in ("0", "1")
                or not env["OMB_THREAD_ID"]
            ):
                return None
            return cls(
                bot,
                env["OMB_THREAD_ID"],
                env["OMB_ROOM"] == "1",
                str(node),
                str(proxy.resolve()),
                env,
                socket=socket,
            )
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            return None

    def filter_roster(self, text: str) -> list[dict]:
        if text.startswith("No other bots you can reach"):
            return []
        if not text.startswith("Bots you can reach"):
            raise ValueError("Invalid native roster")
        # Use only IDs supplied by the authorized native result. Never forward
        # free-form descriptions, tool instructions or arbitrary text to the agent.
        entries = re.findall(r"(?m)^- (.*?) \[id: ([\w-]+), model:", text)
        ids = {key for _, key in entries}
        rows = json.loads((ROOT / "data/bots.json").read_text(encoding="utf-8"))
        bots = [
            {"id": b["id"], "name": b["name"][:100]}
            for b in rows
            if b["id"] != self.bot
            and any(b["id"] == key and label.startswith(b["name"]) for label, key in entries)
        ]
        if (
            not bots
            or len(bots) != len(ids)
            or text.count("[id: ") != len(entries)
            or self.env["OMB_COMMS_TOKEN"] in json.dumps(bots)
        ):
            raise ValueError("Unrecognized native roster")
        return bots

    def clean(self, text: str, limit: int) -> str:
        text = text.replace(self.env["OMB_COMMS_TOKEN"], "[redacted]")
        return text if len(text) <= limit else text[:limit] + "\n...[truncated]"

    def shape(self, op: str, text: str) -> dict:
        if op == "list_bots":
            return {"bots": self.filter_roster(text)}
        if op == "status":
            return {"status": self.clean(text, 8000)}
        body = json.loads(text)
        result: dict = {
            "receipts": [
                {
                    "bot_id": str(x["botId"]),
                    "name": str(x.get("botName") or "")[:100],
                    "outcome": str(x["outcome"]),
                    "assignment_id": str(x.get("requestId") or ""),
                    "detail": self.clean(str(x.get("detail") or ""), 300),
                }
                for x in body["receipts"]
            ]
        }
        if body.get("notSent"):
            result["not_sent"] = self.clean(str(body["notSent"]), 600)
        return result

    async def perform(self, reader, writer, binding, active, op: str, args: dict) -> bool:
        """Run one native tool. False closes the turn's channel."""
        # Most turns never use these tools, and MCP takes more memory than the rest of the gateway.
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        def text_of(result) -> str:
            return " ".join(getattr(x, "text", "") for x in result.content)

        async def refuse(reason: str) -> bool:
            await send(writer, {"refused": binding.turn, "error": reason})
            return True

        cfg = StdioServerParameters(command=self.node, args=[self.proxy], env=self.env)
        with open(os.devnull, "w") as dev:
            async with stdio_client(cfg, errlog=dev) as (r, w), ClientSession(r, w) as client:
                await client.initialize()
                # The native list differs between private and group conversations.
                offered = {t.name for t in (await client.list_tools()).tools}
                if not {TOOLS[op], "list_bots"} <= offered:
                    return await refuse("This tool is not available in this conversation.")
                if op == "coordinate":
                    # Native targets may be names or ID prefixes, and names are not unique.
                    roster = await client.call_tool("list_bots", {}, read_timeout_seconds=5)
                    if roster.is_error:
                        return False
                    known = {b["id"] for b in self.filter_roster(text_of(roster))}
                    if not set(args["bot_ids"]) <= known:
                        return await refuse(
                            "Unknown bot ID, nothing was sent. "
                            "Copy exact IDs from mausbot_list_bots."
                        )
                await send(writer, {"ready": binding.turn})
                if await receive(reader) != {"execute": binding.turn}:
                    return False
                if not active() or not binding.valid(self.bot) or reader.at_eof():
                    return False
                result = await client.call_tool(TOOLS[op], args, read_timeout_seconds=15)
                if not active():
                    return False
                text = text_of(result)
                shaped = (
                    {"error": self.clean(text, 600)} if result.is_error else self.shape(op, text)
                )
                await send(writer, {"turn": binding.turn, "result": shaped})
                return True

    async def serve(self, reader, writer, binding: Binding, active: Callable[[], bool],
                    history: list[dict] | None = None):
        try:
            # The connection lives until turn end. The server never repeats a delegation on it.
            while True:
                request = await receive(reader)
                op, args = request.get("op"), request.get("args")
                if op == "history" and binding.room and active():
                    if request.get("prepare") != asdict(binding):
                        return
                    await send(writer, {"ready": binding.turn})
                    if await receive(reader) != {"execute": binding.turn} or not active():
                        return
                    messages = recent([{"speaker": h["role"], "text": h["text"]}
                                       for h in history or []])
                    await send(writer, {"turn": binding.turn, "result": {"messages": messages}})
                    continue
                if (
                    request.get("prepare") != asdict(binding)
                    or op not in TOOLS
                    or not isinstance(args, dict)
                    or not active()
                    or not await self.perform(reader, writer, binding, active, op, args)
                ):
                    return
        except Exception:
            # SDK exceptions may contain native parameters.
            return
        finally:
            writer.close()

    async def attach(self, turn: Turn) -> asyncio.Task:
        session = turn.session
        b = Binding(
            turn.task_id,
            uuid4().hex,
            self.bot,
            session.target_agent,
            session.session_id,
            self.thread,
            self.room,
            time.monotonic() + turn.timeout,
        )

        def active():
            return (
                turn.current() is self
                and session.active_task_id == b.task
                and session.target_agent == b.agent
                and not session.closed
                and session.session_id == b.session
                and b.valid(self.bot)
                and (self.thread, self.room) == (b.thread, b.room)
            )

        reader, writer = await asyncio.open_unix_connection(self.socket)
        try:
            if not same_user(writer) or not active():
                raise PermissionError
            await send(writer, asdict(b))
            if await receive(reader) != {"registered": b.turn}:
                raise PermissionError
            history = [h for h in session.history
                       if session.group_key and h.get("group") == session.group_key]
            return asyncio.create_task(self.serve(reader, writer, b, active, history))
        except BaseException:
            writer.close()
            raise


class MausBotApp(ChatAppAdapter):
    id = "mausbot"

    def group_prompt(self, prompt, session, tools):
        if not isinstance(tools, Native) or not tools.room:
            return None
        from agentRelay.core.clean import clean_message, is_background

        cleaned = clean_message(prompt)
        if is_background(cleaned):
            return None
        name = group_label(session, self.id, tools.thread)
        return f"[{name}]\n{cleaned}"

    def strip(self, text: str) -> str:
        text = _strip_preamble(text)
        if time_line := _TIME_MARKER.match(text):
            text = text[time_line.end() :]
        if recall := _RECALL.match(text):
            text = text[recall.end() :]
        return text

    def connect(self, servers: list, access: Access) -> Native | None:
        if not access.bot_id or not access.socket_path:
            return None
        return Native.discover(servers, access.bot_id, access.socket_path)

"""OpenBot side of delegation: the gateway calls the local tools OpenBot gives each session.

OpenBot often runs on another computer than AgentRelay, so the per-turn channel is a WebSocket
opened by the gateway. The OpenBot token stays in this process and never reaches the server.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urlsplit

from websockets.asyncio.client import connect

from agentRelay.acp.base import Access, ChatAppAdapter, Turn
from agentRelay.core.agents import BOT_ID_SETTINGS

if TYPE_CHECKING:
    from mcp import ClientSession

logger = logging.getLogger(__name__)

# OpenBot adds each of these as a text block of its own, before the message.
_CONTEXT_BLOCK = re.compile(r"\s*<(openbot[_-][a-z_-]+)>\n.*\n</\1>\s*", re.DOTALL)
# OpenBot also writes these in the same block as the message, always before it.
_PREVIOUS_CHAT = re.compile(
    r"\AContinue this OpenBot conversation\..*"
    r"\n--- end previous transcript ---\n\n--- current message ---\n",
    re.DOTALL,
)
_SENDER_NOTES = (
    r"(?:The person who sent this message shares [^\n]* with you: [^\n]*\n\n)?"
    r"(?:This message is from member [0-9a-f-]{36}\.\n)?"
)
TOOLS = {"list_bots": "list_agents", "coordinate": "send_message", "status": "list_agents"}


def is_context_block(text: str) -> bool:
    """True for text OpenBot wrote for its own agents: instructions, memories, teammates."""
    return _CONTEXT_BLOCK.fullmatch(text) is not None


def strip_notes(text: str) -> str:
    """Remove the old chat, shared computers and member ID that OpenBot puts before a message."""
    text = _PREVIOUS_CHAT.sub("", text)
    if text.startswith("This turn starts with "):
        # Several messages in one, each with its own notes.
        return re.sub(rf"(?m)^{_SENDER_NOTES}", "", text)
    return re.sub(rf"\A{_SENDER_NOTES}", "", text)


def _message(args: dict) -> str:
    parts = [args["message"]]
    if args.get("consult"):
        parts.append("Only give your opinion. Do not take any action.")
    if args.get("rework"):
        parts.append("This is a correction of work you already finished.")
    if args.get("done_when"):
        parts.append(f"Done when: {args['done_when']}")
    return "\n\n".join(parts)


@dataclass(frozen=True)
class OpenBot:
    # The server can be on the other side of the internet.
    attach_timeout: ClassVar[float] = 8

    url: str
    token: str = field(repr=False)

    @classmethod
    def discover(cls, servers: list) -> OpenBot | None:
        """Accept only the tool server OpenBot runs on this computer."""
        try:
            (server,) = [
                s for s in servers if s["name"] == "openbot" and s.get("type") == "http"
            ]
            address = urlsplit(server["url"])
            (auth,) = [
                h["value"] for h in server["headers"] if h["name"].lower() == "authorization"
            ]
            token = auth.removeprefix("Bearer ")
            if (
                address.scheme != "http"
                or address.hostname != "127.0.0.1"
                or not address.port
                or not token
                or token == auth
            ):
                return None
            return cls(server["url"], token)
        except (KeyError, TypeError, ValueError, AttributeError):
            return None

    async def _tool(self, client: ClientSession, name: str, args: dict) -> tuple[bool, str]:
        result = await client.call_tool(name, args)
        text = " ".join(getattr(x, "text", "") for x in result.content)
        return not result.is_error, text.replace(self.token, "[redacted]")

    async def _agents(self, client: ClientSession) -> list[dict]:
        ok, text = await self._tool(client, "list_agents", {})
        if not ok:
            raise ValueError("OpenBot did not list its agents")
        return json.loads(text)["agents"]

    async def perform(self, ws, turn: str, active: Callable[[], bool], op: str, args: dict) -> bool:
        """Run one tool. False closes the turn's channel."""
        # Most turns never use these tools, and MCP takes more memory than the rest of the gateway.
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        headers = {"Authorization": f"Bearer {self.token}"}
        # A proxy must never see the local token.
        async with (
            httpx2.AsyncClient(headers=headers, timeout=25, trust_env=False) as http,
            streamable_http_client(self.url, http_client=http) as streams,
            ClientSession(streams[0], streams[1]) as client,
        ):
            await client.initialize()
            offered = {t.name for t in (await client.list_tools()).tools}
            reason = None
            agents: list[dict] = []
            if not {TOOLS[op], "list_agents"} <= offered:
                reason = "This tool is not available in this conversation."
            else:
                agents = await self._agents(client)
                if op == "coordinate" and not set(args["bot_ids"]) <= {a["id"] for a in agents}:
                    reason = (
                        "Unknown bot ID, nothing was sent. Copy exact IDs from mausbot_list_bots."
                    )
            if reason:
                await ws.send(json.dumps({"refused": turn, "error": reason}))
                return True
            await ws.send(json.dumps({"ready": turn}))
            if json.loads(await ws.recv()) != {"execute": turn} or not active():
                return False
            if op == "list_bots":
                # Descriptions are free text: only pass IDs and names on.
                result = {"bots": [{"id": a["id"], "name": a["name"][:100]} for a in agents]}
            elif op == "status":
                lines = [f"{a['name'][:100]}: {a.get('status', 'unknown')}" for a in agents]
                result = {"status": "\n".join(lines)[:8000]}
            else:
                result = await self._send(client, agents, args)
            if not active():
                return False
            await ws.send(json.dumps({"turn": turn, "result": result}, ensure_ascii=False))
            return True

    async def _send(self, client: ClientSession, agents: list[dict], args: dict) -> dict:
        request = {"recipientAgentIds": args["bot_ids"], "text": _message(args)}
        if args.get("answers"):
            request["replyToMessageId"] = args["answers"]
        ok, text = await self._tool(client, "send_message", request)
        if not ok:
            return {"error": text[:600]}
        try:
            message_id = str(json.loads(text).get("messageId") or "")
        except (ValueError, AttributeError):
            # The message is sent. Only its ID is unknown.
            message_id = ""
        names = {a["id"]: a["name"][:100] for a in agents}
        return {
            "receipts": [
                {
                    "bot_id": bot,
                    "name": names[bot],
                    "outcome": "queued",
                    "assignment_id": message_id,
                    "detail": "",
                }
                for bot in args["bot_ids"]
            ]
        }

    async def serve(self, ws, turn: str, active: Callable[[], bool]) -> None:
        try:
            while True:
                request = json.loads(await ws.recv())
                op, args = request.get("op"), request.get("args")
                if (
                    (request.get("prepare") or {}).get("turn") != turn
                    or op not in TOOLS
                    or not isinstance(args, dict)
                    or not active()
                    or not await self.perform(ws, turn, active, op, args)
                ):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Messages of these errors can contain the local address or private text.
            logger.info("OpenBot channel closed: %s", type(exc).__name__)
        finally:
            await ws.close()

    async def attach(self, turn: Turn) -> asyncio.Task:
        session, task_id = turn.session, turn.task_id

        def active() -> bool:
            return (
                turn.current() is self
                and session.active_task_id == task_id
                and not session.closed
            )

        address = "ws" + turn.base_url.removeprefix("http") + "/api/turn"
        ws = await connect(address, additional_headers={"Authorization": f"Bearer {turn.token}"})
        try:
            await ws.send(json.dumps({
                "task": task_id, "agent": session.target_agent,
                "session": session.session_id, "seconds": turn.timeout,
            }))
            registered = json.loads(await ws.recv())["registered"]
            return asyncio.create_task(self.serve(ws, registered, active))
        except BaseException:
            await ws.close()
            raise


class OpenBotApp(ChatAppAdapter):
    id = "openbot"

    def is_context(self, text: str) -> bool:
        return is_context_block(text)

    def strip(self, text: str) -> str:
        return strip_notes(text)

    def connect(self, servers: list, access: Access) -> OpenBot | None:
        return OpenBot.discover(servers) if access.target in BOT_ID_SETTINGS else None

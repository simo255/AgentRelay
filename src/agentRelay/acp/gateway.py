"""NDJSON JSON-RPC 2.0 ACP Gateway compatible with OpenMausBot customAcp."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

import httpx

from agentRelay.acp.native import Native
from agentRelay.acp.openbot import OpenBot, is_context_block, strip_notes
from agentRelay.acp.roster import BOT_ID_SETTINGS
from agentRelay.acp.sessions import VALID_TARGETS, ACPSession, ACPSessionStore

logger = logging.getLogger(__name__)

TARGET_LABELS: dict[str, str] = {
    "dots": "OpenAI Dots (AgentRelay)",
    "duet": "Claude Duet (AgentRelay)",
    "gemini": "Gemini Agent (AgentRelay)",
    "muse": "Meta Muse (AgentRelay)",
}

PROGRESS_DELAY = 8.0
PROGRESS_POLL_SEC = 4.0
PROGRESS_UPDATE_SEC = 20.0
# OpenMausBot cuts longer step titles.
MAX_STEP_TITLE = 80
WAIT_SLICE_SEC = 55.0
RECONNECT_DELAY = 2.0
CLEANUP_EVERY_SEC = 86400


def _config_options(current_target: str, locked: bool = False) -> list[dict[str, Any]]:
    return [
        {
            "id": "model",
            "name": "Target Agent",
            "type": "select",
            "category": "model",
            "currentValue": current_target,
            "options": [
                {"value": tid, "name": TARGET_LABELS[tid]}
                for tid in ((current_target,) if locked else VALID_TARGETS)
            ],
        }
    ]


_MAUSBOT_TIME_MARKER = re.compile(
    r"Current time when this message was sent:[^\n]*\r?\n+",
    re.IGNORECASE,
)


# Passages of other conversations. OpenMausBot removes both markers from the passages themselves.
_MAUSBOT_RECALL = re.compile(
    r"Recalled for this message\b.*?\[end of recalled passages[^\]\n]*\]\s*", re.DOTALL
)


def _strip_mausbot_context(text: str) -> str:
    """Keep only the message: cloud agents have their own memory and must not read other chats."""
    stripped = _strip_mausbot_preamble(strip_notes(text.replace("\r\n", "\n").strip()))
    if time_line := _MAUSBOT_TIME_MARKER.match(stripped):
        stripped = stripped[time_line.end() :]
    if recall := _MAUSBOT_RECALL.match(stripped):
        stripped = stripped[recall.end() :]
    return stripped.strip()


def _strip_mausbot_preamble(text: str) -> str:
    """Strip OpenMausBot's internal system prompt preamble when present."""
    stripped = text.strip()
    if "Current time when this message was sent:" not in stripped:
        return stripped
    matches = list(_MAUSBOT_TIME_MARKER.finditer(stripped))
    if not matches:
        return stripped
    last_match = matches[-1]
    prefix = stripped[: last_match.start()]
    if "OpenMausBot" in prefix or prefix.lstrip().startswith("You are "):
        remainder = stripped[last_match.end() :].strip()
        if remainder:
            return remainder
    return stripped


def _extract_prompt_text(prompt_blocks: Any) -> str:
    if isinstance(prompt_blocks, str):
        return _strip_mausbot_context(prompt_blocks)
    if not isinstance(prompt_blocks, list):
        return ""
    parts: list[str] = []
    for block in prompt_blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip() and not is_context_block(text):
                parts.append(text.strip())
    return _strip_mausbot_context("\n\n".join(parts))


class ACPGateway:
    """Universal ACP Gateway bridging OpenMausBot customAcp <-> AgentRelay."""

    def __init__(
        self,
        base_url: str,
        token: str,
        default_target: str = "dots",
        timeout_sec: float = 180.0,
        session_store: ACPSessionStore | None = None,
        http_client: httpx.AsyncClient | None = None,
        write_line: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        *,
        bot_id: str = "",
        socket_path: str = "",
        only_target: bool = False,
    ) -> None:
        if default_target not in VALID_TARGETS:
            raise ValueError(
                f"Unsupported target '{default_target}'. Choose from: {VALID_TARGETS}"
            )
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.default_target = default_target
        self.bot_id = bot_id if default_target in BOT_ID_SETTINGS else ""
        # A dedicated bot must not offer or reach another agent.
        self.locked = only_target or bool(self.bot_id)
        self.socket_path = socket_path
        self.native: dict[str, Native | OpenBot] = {}
        self.app: str | None = None
        self._stop: asyncio.Task[None] | None = None
        self.timeout_sec = timeout_sec
        self.store = session_store or ACPSessionStore()
        self._external_client = http_client
        self._write_line_cb = write_line
        self._write_lock = asyncio.Lock()
        self._inflight_prompts: dict[str, asyncio.Task[None]] = {}
        self._steer_locks: dict[str, asyncio.Lock] = {}
        self._creating: set[str] = set()
        self._cancel_requested: set[str] = set()
        # The step shown as running in the chat, for each task.
        self._open_steps: dict[str, str] = {}
        self._queues: dict[str, deque[tuple[Any, str]]] = {}
        self._processed_requests: set[str] = set()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._write_line_cb is None:
            raise RuntimeError("No output writer configured for ACPGateway")
        async with self._write_lock:
            await self._write_line_cb(payload)

    async def _reply(self, req_id: Any, result: dict[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    async def _reply_error(self, req_id: Any, code: int, message: str) -> None:
        await self._send(
            {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}
        )

    async def _emit_text_chunk(self, session_id: str, text: str) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": text},
                    },
                },
            }
        )

    async def _create_relay_task(
        self,
        client: httpx.AsyncClient,
        session: ACPSession,
        prompt_text: str,
        title: str | None = None,
        wake: bool = True,
    ) -> str:
        task_title = (
            title.strip()[:80]
            if title and title.strip()
            else (prompt_text.splitlines()[0][:80] if prompt_text else "MausBot ACP Turn")
        )
        payload = {
            "from_agent": "mausbot",
            "to_agent": session.target_agent,
            "title": task_title,
            "instructions": prompt_text,
            "wake_target": wake,
            "notify_origin": False,
        }
        if self.app:
            payload["app"] = self.app
        resp = await client.post(
            f"{self.base_url}/api/tasks",
            json=payload,
            headers=self._headers(),
        )
        resp.raise_for_status()
        return str(resp.json()["task"]["id"])

    async def _wait_relay_task(
        self, client: httpx.AsyncClient, task_id: str
    ) -> dict[str, Any] | None:
        """Wait for the reply. The task is stored, so a server restart does not end the wait."""
        deadline = time.monotonic() + self.timeout_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining < 0.05:
                return None
            slice_sec = max(0.1, min(WAIT_SLICE_SEC, remaining))
            try:
                resp = await client.get(
                    f"{self.base_url}/api/tasks/{task_id}/wait",
                    params={"timeout": round(slice_sec, 2)},
                    headers=self._headers(),
                    timeout=slice_sec + 10.0,
                )
            except httpx.TransportError as exc:
                logger.warning("AgentRelay unreachable, still waiting for %s: %r", task_id, exc)
                await asyncio.sleep(min(RECONNECT_DELAY, remaining))
                continue
            if resp.status_code == 408:
                continue
            # A reverse proxy answers these while the server restarts.
            if resp.status_code in {502, 503, 504}:
                await asyncio.sleep(min(RECONNECT_DELAY, remaining))
                continue
            resp.raise_for_status()
            return dict(resp.json())

    async def _cancel_relay_task(
        self, client: httpx.AsyncClient, task_id: str, reason: str | None = None
    ) -> None:
        try:
            await client.post(
                f"{self.base_url}/api/tasks/{task_id}/cancel",
                params={"reason": reason} if reason else None,
                headers=self._headers(),
                timeout=10.0,
            )
        except Exception as exc:
            logger.warning("Failed to cancel relay task %s: %s", task_id, exc)

    async def _steer(self, client: httpx.AsyncClient, session: ACPSession,
                     req_id: Any, text: str) -> None:
        sid = session.session_id
        accepted = False
        async with self._steer_locks.setdefault(sid, asyncio.Lock()):
            task_id = session.active_task_id
            if text and task_id and sid in self._inflight_prompts:
                try:
                    response = await client.post(
                        f"{self.base_url}/api/tasks/{task_id}/steer",
                        json={"text": text}, headers=self._headers(), timeout=5,
                    )
                    accepted = response.status_code == 200 and response.json().get("accepted")
                except (httpx.HTTPError, ValueError):
                    logger.warning("Steer request failed for %s", task_id)
            line = ("\u23e9 Steer queued for the active turn: update received"
                    if accepted else "\u26a0\ufe0f Steer failed: no active turn")
            await self._emit_text_chunk(sid, line)
            await self._reply(req_id, {"stopReason": "end_turn"})

    async def _read_note(
        self, client: httpx.AsyncClient, task_id: str, seen: int, wait: float
    ) -> dict[str, Any]:
        """Wait for a new note about the work of the agent. Progress must never end a chat."""
        try:
            resp = await client.get(
                f"{self.base_url}/api/tasks/{task_id}/progress",
                params={"seen": seen, "wait": round(wait, 2)},
                headers=self._headers(),
                timeout=wait + 5.0,
            )
            return dict(resp.json()) if resp.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            return {}

    async def _progress(
        self, client: httpx.AsyncClient, sid: str, task_id: str, target: str
    ) -> None:
        """Show each note of the agent as a new step.

        OpenMausBot reads the title of a step only when it starts, so renaming one shows nothing.
        """
        title, count, seen = "", 0, 0
        # When to show something even without a new note.
        due = time.monotonic() + PROGRESS_DELAY
        while True:
            wait = max(0.0, due - time.monotonic())
            answer = await self._read_note(client, task_id, seen, wait)
            seen = answer.get("count", seen)
            now = time.monotonic()
            # Keep the current step when the server cannot be reached.
            wanted = answer.get("note") or title or (f"Waiting for {target}" if now >= due else "")
            if len(wanted) > MAX_STEP_TITLE:
                wanted = wanted[: MAX_STEP_TITLE - 1].rstrip() + "…"
            if wanted != title:
                if previous := self._open_steps.get(task_id):
                    await self._tool_status(sid, previous, "completed", title)
                step = f"{task_id}-{count}"
                self._open_steps[task_id] = step
                await self._tool_status(sid, step, "in_progress", wanted, True)
                title, count, due = wanted, count + 1, now + PROGRESS_UPDATE_SEC
            elif now >= due:
                if title:
                    await self._tool_status(sid, self._open_steps[task_id], "in_progress", title)
                due = now + PROGRESS_UPDATE_SEC
            else:
                # The server is older or unreachable, so it did not wait.
                await asyncio.sleep(min(PROGRESS_POLL_SEC, due - now))

    async def _tool_status(
        self, sid: str, step_id: str, status: str, title: str, first: bool = False
    ) -> None:
        update = {
            "sessionUpdate": "tool_call" if first else "tool_call_update",
            "toolCallId": step_id,
            "title": title,
            "status": status,
        }
        await self._send({"jsonrpc": "2.0", "method": "session/update",
                          "params": {"sessionId": sid, "update": update}})

    async def _drain(
        self, session: ACPSession, client: httpx.AsyncClient
    ) -> None:
        sid = session.session_id
        queue = self._queues[sid]
        try:
            while queue:
                req_id, text = queue.popleft()
                await self._run_prompt_turn(req_id, session, text, client)
        finally:
            self._steer_locks.pop(sid, None)
            self._queues.pop(sid, None)
            self._inflight_prompts.pop(sid, None)

    async def _run_prompt_turn(
        self,
        req_id: Any,
        session: ACPSession,
        user_text: str,
        client: httpx.AsyncClient,
    ) -> None:
        task_id: str | None = None
        listener = None
        sid = session.session_id
        native = self.native.get(sid)
        try:
            clean_title = (
                user_text.splitlines()[0][:80] if user_text else "MausBot ACP Turn"
            )
            self._creating.add(session.session_id)
            task_id = await self._create_relay_task(
                client, session, user_text, title=clean_title, wake=native is None
            )
            self._creating.discard(session.session_id)
            if session.session_id in self._cancel_requested:
                raise asyncio.CancelledError
            session.active_task_id = task_id
            self.store.save()
            if native:
                try:
                    def current() -> Native | OpenBot | None:
                        return None if sid in self._cancel_requested else self.native.get(sid)

                    if isinstance(native, OpenBot):
                        # The server can be on the other side of the internet.
                        listener = await asyncio.wait_for(native.attach(
                            self.base_url, self.token, session, task_id, self.timeout_sec, current
                        ), 8)
                    else:
                        listener = await asyncio.wait_for(native.attach(
                            self.socket_path, session, task_id, self.timeout_sec, current
                        ), 2)
                except Exception:
                    logger.warning("Native roster unavailable for this turn")
                # A normal chat remains usable when native tools are unavailable.
                response = await client.post(
                    f"{self.base_url}/api/tasks/{task_id}/dispatch", headers=self._headers()
                )
                response.raise_for_status()

            if session.target_agent == "dots":
                await self._send({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {"sessionId": session.session_id, "update": {
                        "sessionUpdate": "available_commands_update",
                        "availableCommands": [{"name": "steer", "description": "Update this turn",
                                               "input": {"hint": "Correction"}}],
                    }},
                })
            progress = asyncio.create_task(
                self._progress(client, session.session_id, task_id, session.target_agent)
            )
            completed = None
            try:
                completed = await self._wait_relay_task(client, task_id)
            finally:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
                if step := self._open_steps.pop(task_id, None):
                    ok = completed and completed.get("status") == "completed"
                    await self._tool_status(
                        session.session_id, step, "completed" if ok else "failed",
                        "Reply received" if ok else "Wait ended without a reply",
                    )
            # Finish the command acknowledgement before returning the original answer.
            async with self._steer_locks.setdefault(session.session_id, asyncio.Lock()):
                session.active_task_id = None
            if completed is None:
                await self._cancel_relay_task(client, task_id, "timeout")
                await self._emit_text_chunk(
                    session.session_id,
                    f"Timed out after {int(self.timeout_sec)}s waiting for {session.target_agent}. "
                    "If it replies later, the answer is saved in the AgentRelay dashboard.",
                )
                await self._reply(req_id, {"stopReason": "end_turn"})
                return

            if completed.get("id") != task_id:
                raise RuntimeError("Task correlation mismatch")

            status = completed.get("status")
            if status == "completed":
                answer = str(completed.get("result") or "")
                session.append_turn(user_text, answer)
                await self._emit_text_chunk(session.session_id, answer)
            else:
                err = completed.get("error_message") or completed.get("result") or "Task failed"
                await self._emit_text_chunk(
                    session.session_id, f"[{session.target_agent} error] {err}"
                )

            await self._reply(req_id, {"stopReason": "end_turn"})
        except asyncio.CancelledError:
            self._cancel_requested.add(sid)
            if task_id:
                await self._cancel_relay_task(client, task_id)
            await self._reply(req_id, {"stopReason": "cancelled"})
        except Exception as exc:
            if task_id:
                await self._cancel_relay_task(client, task_id)
            logger.exception("ACP prompt turn failed")
            await self._reply_error(req_id, -32603, str(exc))
        finally:
            if listener:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
            self._creating.discard(session.session_id)
            self._cancel_requested.discard(session.session_id)
            session.active_task_id = None
            self.store.save()

    def _bind_native(self, session: ACPSession, params: dict) -> None:
        self.native.pop(session.session_id, None)
        servers = params.get("mcpServers") or []
        if session.target_agent in BOT_ID_SETTINGS and (openbot := OpenBot.discover(servers)):
            self.native[session.session_id] = openbot
        elif self.bot_id and self.socket_path and session.target_agent == self.default_target:
            native = Native.discover(servers, self.bot_id)
            if native:
                self.native[session.session_id] = native

    async def handle_message(
        self, message: dict[str, Any], client: httpx.AsyncClient
    ) -> None:
        """Process a single incoming JSON-RPC 2.0 request or notification."""
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}

        if method == "initialize":
            # OpenMausBot is the default. Other apps must not appear under its name.
            client_info = params.get("clientInfo")
            if isinstance(client_info, dict) and client_info.get("name") == "openbot":
                self.app = "openbot"
            await self._reply(
                req_id,
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "agentRelay-acp", "version": "0.1.0"},
                    "agentCapabilities": {
                        "loadSession": True,
                        "promptCapabilities": {
                            "image": False,
                            "audio": False,
                            "embeddedContext": False,
                        },
                        "sessionCapabilities": {
                            "close": {},
                            "resume": {},
                        },
                    },
                    "authMethods": [],
                },
            )
            return

        if method == "session/new":
            cwd = str(params.get("cwd", ""))
            session = self.store.create(target_agent=self.default_target, cwd=cwd)
            self._bind_native(session, params)
            await self._reply(
                req_id,
                {
                    "sessionId": session.session_id,
                    "configOptions": _config_options(session.target_agent, self.locked),
                },
            )
            return

        if method in {"session/load", "session/resume"}:
            session_id = str(params.get("sessionId", ""))
            session = self.store.get(session_id)
            if session is None:
                await self._reply_error(req_id, -32002, f"Session not found: {session_id}")
                return
            if self.locked and session_id in self._inflight_prompts:
                await self._reply_error(req_id, -32602, "Session is busy")
                return
            if self.locked and session.target_agent != self.default_target:
                await self._reply_error(req_id, -32602, "Wrong provider for this bot")
                return
            session.closed = False
            self.store.save()
            self._bind_native(session, params)
            await self._reply(
                req_id,
                {
                    "sessionId": session.session_id,
                    "configOptions": _config_options(session.target_agent, self.locked),
                },
            )
            return

        if method in {"session/set_config_option", "session/set_model"}:
            session_id = str(params.get("sessionId", ""))
            session = self.store.get(session_id)
            if session is None:
                await self._reply_error(req_id, -32002, f"Session not found: {session_id}")
                return
            candidate = str(params.get("value") or params.get("modelId") or "").strip().lower()
            if self.locked and candidate != self.default_target:
                await self._reply_error(
                    req_id, -32602, f"This bot is bound to {self.default_target}"
                )
                return
            if candidate in VALID_TARGETS:
                session.target_agent = candidate
                self.store.save()
            await self._reply(
                req_id,
                {"configOptions": _config_options(session.target_agent, self.locked)},
            )
            return

        if method == "session/close":
            session_id = str(params.get("sessionId", ""))
            session = self.store.get(session_id)
            if session is not None:
                self.native.pop(session_id, None)
                session.closed = True
                self.store.save()
            await self._reply(req_id, {})
            return

        if method == "session/cancel":
            session_id = str(params.get("sessionId", ""))
            inflight = self._inflight_prompts.get(session_id)
            if inflight is not None and not inflight.done():
                if session_id in self._creating:
                    self._cancel_requested.add(session_id)
                elif self.store.get(session_id).active_task_id:
                    self._cancel_requested.add(session_id)
                    inflight.cancel()
                elif self._queues[session_id]:
                    cancelled_id, _ = self._queues[session_id].popleft()
                    await self._reply(cancelled_id, {"stopReason": "cancelled"})
            elif (session := self.store.get(session_id)) and session.active_task_id:
                await self._cancel_relay_task(client, session.active_task_id)
            if req_id is not None:
                await self._reply(req_id, {})
            return

        if method == "session/prompt":
            session_id = str(params.get("sessionId", ""))
            session = self.store.get(session_id)
            if session is None:
                await self._reply_error(req_id, -32002, f"Session not found: {session_id}")
                return

            if self.locked and (
                session.target_agent != self.default_target or session.closed
            ):
                await self._reply_error(req_id, -32602, "Invalid session for this bot")
                return
            dedup_key = f"{session_id}:{req_id}"
            if req_id is not None and dedup_key in self._processed_requests:
                await self._reply(req_id, {"stopReason": "end_turn"})
                return

            user_text = _extract_prompt_text(params.get("prompt"))
            if not user_text:
                await self._reply(req_id, {"stopReason": "end_turn"})
                return

            if req_id is not None:
                self._processed_requests.add(dedup_key)

            if session.target_agent == "dots" and user_text.split(maxsplit=1)[0] == "/steer":
                await self._steer(client, session, req_id, user_text[6:].strip())
                return

            queue = self._queues.setdefault(session_id, deque())
            queue.append((req_id, user_text))
            if session_id not in self._inflight_prompts:
                self._inflight_prompts[session_id] = asyncio.create_task(
                    self._drain(session, client)
                )
            return

        if req_id is not None:
            await self._reply_error(req_id, -32601, f"Method not found: {method}")

    async def _clean_daily(self) -> None:
        """Saving also drops expired chat history, at startup and then once a day."""
        while True:
            self.store.save()
            await asyncio.sleep(CLEANUP_EVERY_SEC)

    async def _stop_turns(self) -> None:
        """Cancel the open messages once, even when the input closes and a signal arrives together.

        A second cancel would interrupt the request that closes the message on the server.
        """
        if self._stop is None:
            self._stop = asyncio.create_task(self._cancel_turns())
        await asyncio.shield(self._stop)

    async def _cancel_turns(self) -> None:
        for queue in self._queues.values():
            queue.clear()
        turns = [task for task in self._inflight_prompts.values() if not task.done()]
        for task in turns:
            task.cancel()
        await asyncio.gather(*turns, return_exceptions=True)

    async def _exit_on_signal(self) -> None:
        await self._stop_turns()
        # A normal exit would wait for the thread that still reads the input.
        os._exit(0)

    async def run_stdio(self) -> None:
        """Run the NDJSON ACP event loop over sys.stdin and sys.stdout."""
        import sys

        # Windows pipes use the local code page, but ACP is always UTF-8.
        for stream in (sys.stdin, sys.stdout):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")

        async def write_stdout(obj: dict[str, Any]) -> None:
            line = json.dumps(obj, ensure_ascii=False) + "\n"
            sys.stdout.write(line)
            sys.stdout.flush()

        self._write_line_cb = write_stdout

        owns_client = self._external_client is None
        client = self._external_client or httpx.AsyncClient(timeout=30.0)
        cleanup = asyncio.create_task(self._clean_daily())
        # OpenBot stops its gateways with this signal. Windows has no equivalent.
        signal_tasks: list[asyncio.Task[None]] = []
        with suppress(NotImplementedError):
            asyncio.get_running_loop().add_signal_handler(
                signal.SIGTERM,
                lambda: signal_tasks.append(asyncio.create_task(self._exit_on_signal())),
            )
        try:
            while True:
                raw_line = await asyncio.to_thread(sys.stdin.readline)
                if not raw_line:
                    break
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    logger.warning("Ignoring invalid JSON-RPC line: %s", exc)
                    continue
                if isinstance(msg, dict):
                    await self.handle_message(msg, client)
        finally:
            cleanup.cancel()
            await self._stop_turns()
            if owns_client:
                await client.aclose()

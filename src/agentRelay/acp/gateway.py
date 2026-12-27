"""NDJSON JSON-RPC 2.0 ACP Gateway compatible with OpenMausBot customAcp."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

import httpx

from agentRelay import __version__
from agentRelay.acp.apps import connect_tools, local_reply, message_text, prompt_for_agent
from agentRelay.acp.attachments import Attachment, extract_attachments, format_attachments
from agentRelay.acp.base import Access, ChatTools, Turn
from agentRelay.acp.sessions import ACPSession, ACPSessionStore
from agentRelay.core.agents import (
    AGENTS,
    BOT_ID_SETTINGS,
    CHAT_AGENTS,
    GEMINI_DEFAULT_EFFORT,
    GEMINI_EFFORT_LABELS,
    GEMINI_EFFORT_OPTIONS,
    GEMINI_EFFORT_VALUES,
    GEMINI_NOT_STOPPED,
    normalize_gemini_effort,
)
from agentRelay.core.apps import app_from_client

logger = logging.getLogger(__name__)

PROGRESS_DELAY = 8.0
PROGRESS_POLL_SEC = 4.0
PROGRESS_UPDATE_SEC = 20.0
# OpenMausBot cuts longer step titles.
MAX_STEP_TITLE = 80
WAIT_SLICE_SEC = 55.0
RECONNECT_DELAY = 2.0
# An update restarts the server in a few seconds.
RESTART_WAIT_SEC = 20.0
CLEANUP_EVERY_SEC = 86400


def _thread_key(session: ACPSession) -> str:
    base = f"group:{session.group_key}" if session.group_key else f"acp:{session.session_id}"
    key = f"{base}:g{session.thread_generation}" if session.thread_generation > 0 else base
    if len(key) > 128:
        return f"acp:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]}"
    return key


def _available_commands(target_agent: str) -> list[dict[str, Any]]:
    commands: list[dict[str, Any]] = [
        {"name": "status", "description": "Show agent status and quota"}
    ]
    if target_agent == "dots":
        commands.insert(
            0,
            {"name": "steer", "description": "Update this turn", "input": {"hint": "Correction"}},
        )
    elif target_agent == "gemini":
        commands.insert(
            0,
            {"name": "new", "description": "Start a new Gemini conversation"},
        )
    return commands


def _config_options(
    current_target: str,
    locked: bool = False,
    reasoning_effort: str = GEMINI_DEFAULT_EFFORT,
) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = [
        {
            "id": "model",
            "name": "Target Agent",
            "type": "select",
            "category": "model",
            "currentValue": current_target,
            "options": [
                {"value": tid, "name": f"{AGENTS[tid].name} (AgentRelay)"}
                for tid in ((current_target,) if locked else CHAT_AGENTS)
            ],
        }
    ]
    if current_target == "gemini":
        current_effort = (
            reasoning_effort
            if reasoning_effort in GEMINI_EFFORT_VALUES
            else GEMINI_DEFAULT_EFFORT
        )
        options.append(
            {
                "id": "thought_level",
                "name": "Reasoning Effort",
                "type": "select",
                "category": "thought_level",
                "currentValue": current_effort,
                "options": [
                    {"value": val, "name": label} for val, label in GEMINI_EFFORT_OPTIONS
                ],
            }
        )
    return options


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
        if default_target not in CHAT_AGENTS:
            raise ValueError(
                f"Unsupported target '{default_target}'. Choose from: {CHAT_AGENTS}"
            )
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.default_target = default_target
        self.bot_id = bot_id if default_target in BOT_ID_SETTINGS else ""
        # A dedicated bot must not offer or reach another agent.
        self.locked = only_target or bool(self.bot_id)
        self.socket_path = socket_path
        self.native: dict[str, ChatTools] = {}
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
        self._queues: dict[str, deque[tuple[Any, str, list[Attachment]]]] = {}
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

    async def _emit_usage_update(self, session_id: str, percent: int) -> None:
        await self._send(
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "usage_update",
                        "used": max(0, min(100, int(percent))),
                        "size": 100,
                    },
                },
            }
        )

    async def _push_muse_usage(self, client: httpx.AsyncClient, sid: str) -> None:
        try:
            resp = await client.get(
                f"{self.base_url}/api/agents/muse/status",
                headers=self._headers(),
                timeout=3.0,
            )
            if resp.status_code != 200:
                return
            quota = resp.json().get("quota")
            if isinstance(quota, dict) and isinstance(quota.get("percent"), int):
                await self._emit_usage_update(sid, quota["percent"])
        except Exception:
            pass

    async def _status(
        self, client: httpx.AsyncClient, session: ACPSession, req_id: Any
    ) -> None:
        sid = session.session_id
        try:
            resp = await client.get(
                f"{self.base_url}/api/agents/{session.target_agent}/status",
                headers=self._headers(),
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("Status check failed for %s: %s", session.target_agent, exc)
            await self._emit_text_chunk(sid, "⚠️ Could not reach AgentRelay to check status.")
            await self._reply(req_id, {"stopReason": "end_turn"})
            return

        status = str(data.get("status") or "unknown")
        icons = {"active": "🟢", "ready": "🟢", "asleep": "🟡", "disconnected": "🔴"}
        icon = icons.get(status, "⚪")
        display_name = str(data.get("display_name") or session.target_agent)
        lines = [
            f"**{display_name}** — {icon} {status.capitalize()}",
            f"- Pending tasks: {int(data.get('pending_tasks') or 0)}",
        ]
        quota = data.get("quota")
        if isinstance(quota, dict):
            if isinstance(quota.get("percent"), int):
                await self._emit_usage_update(sid, quota["percent"])
            if quota.get("text"):
                lines.append(f"- Quota: {quota['text']}")
        if data.get("issue_title"):
            lines.append(f"- ⚠️ {data['issue_title']}")
        if session.target_agent == "gemini" and session.thread_generation > 0:
            lines.append(f"- Conversation: #{session.thread_generation + 1} (reset via /new)")
        if session.target_agent == "gemini" and session.reasoning_effort != GEMINI_DEFAULT_EFFORT:
            label = GEMINI_EFFORT_LABELS.get(
                session.reasoning_effort, session.reasoning_effort
            )
            lines.append(f"- Reasoning effort: {label}")
        if data.get("version"):
            lines.append(f"- AgentRelay: `{data['version']}`")
        await self._emit_text_chunk(sid, "\n".join(lines))
        await self._reply(req_id, {"stopReason": "end_turn"})

    async def _post_when_up(
        self, client: httpx.AsyncClient, sid: str, path: str, **options: Any
    ) -> httpx.Response:
        """Wait while the server restarts. A refused connection means that it received nothing,
        so trying again cannot send a message twice."""
        deadline = time.monotonic() + RESTART_WAIT_SEC
        extra_headers = options.pop("headers", None)
        headers = {**self._headers(), **(extra_headers or {})}
        while True:
            try:
                resp = await client.post(
                    f"{self.base_url}{path}", headers=headers, **options
                )
                resp.raise_for_status()
                return resp
            except httpx.ConnectError:
                if sid in self._cancel_requested:
                    raise asyncio.CancelledError from None
                if time.monotonic() >= deadline:
                    raise
                logger.warning("AgentRelay unreachable, trying again")
                await asyncio.sleep(RECONNECT_DELAY)

    async def _upload_attachment(
        self,
        client: httpx.AsyncClient,
        sid: str,
        name: str,
        mime_type: str,
        data: bytes,
        *,
        private: bool = False,
    ) -> dict[str, Any] | None:
        try:
            params: dict[str, str] = {"name": name}
            if private:
                params["private"] = "true"
            resp = await self._post_when_up(
                client,
                sid,
                "/api/files",
                params=params,
                content=data,
                headers={"Content-Type": mime_type or "application/octet-stream"},
            )
            return dict(resp.json())
        except Exception as exc:
            logger.warning("Failed to upload attachment %s: %s", name, exc)
            return None

    async def _create_relay_task(
        self,
        client: httpx.AsyncClient,
        session: ACPSession,
        prompt_text: str,
        title: str | None = None,
        wake: bool = True,
        attachment_ids: list[str] | tuple[str, ...] = (),
    ) -> str:
        task_title = (
            title.strip()[:80]
            if title and title.strip()
            else (prompt_text.splitlines()[0][:80] if prompt_text else "MausBot ACP Turn")
        )
        payload: dict[str, Any] = {
            "from_agent": "mausbot",
            "to_agent": session.target_agent,
            "title": task_title,
            "instructions": prompt_text,
            "wake_target": wake,
            "notify_origin": False,
            "thread_key": _thread_key(session),
        }
        if attachment_ids:
            payload["attachment_ids"] = list(attachment_ids)
        if (
            session.target_agent == "gemini"
            and session.reasoning_effort in GEMINI_EFFORT_VALUES
            and session.reasoning_effort != GEMINI_DEFAULT_EFFORT
        ):
            payload["reasoning_effort"] = session.reasoning_effort
        if self.app:
            payload["app"] = self.app
        resp = await self._post_when_up(client, session.session_id, "/api/tasks", json=payload)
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
    ) -> str | None:
        """Close the message. Return the reason saved by the server."""
        try:
            response = await client.post(
                f"{self.base_url}/api/tasks/{task_id}/cancel",
                params={"reason": reason} if reason else None,
                headers=self._headers(),
                timeout=10.0,
            )
            response.raise_for_status()
            return response.json().get("error_message")
        except Exception as exc:
            logger.warning("Failed to cancel relay task %s: %s", task_id, exc)
            return None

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

    async def _stream(
        self,
        client: httpx.AsyncClient,
        sid: str,
        task_id: str,
        streamed: list[str],
    ) -> None:
        """Forward live streamed text chunks from AgentRelay to the ACP chat."""
        offset = 0
        while True:
            try:
                resp = await client.get(
                    f"{self.base_url}/api/tasks/{task_id}/stream",
                    params={"offset": offset, "wait": 20.0},
                    headers=self._headers(),
                    timeout=25.0,
                )
            except (httpx.HTTPError, ValueError):
                await asyncio.sleep(1.0)
                continue
            if resp.status_code == 404:
                return
            if resp.status_code != 200:
                await asyncio.sleep(1.0)
                continue
            try:
                data = resp.json()
            except ValueError:
                await asyncio.sleep(1.0)
                continue
            chunk = str(data.get("text") or "")
            offset = int(data.get("offset", offset))
            done = bool(data.get("done"))
            if chunk:
                if step := self._open_steps.pop(task_id, None):
                    await self._tool_status(sid, step, "completed", "Streaming reply")
                streamed.append(chunk)
                await self._emit_text_chunk(sid, chunk)
            if done:
                return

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
                req_id, text, attachments = queue.popleft()
                await self._run_prompt_turn(req_id, session, text, client, attachments)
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
        attachments: list[Attachment] | tuple[Attachment, ...] = (),
    ) -> None:
        task_id: str | None = None
        listener = None
        sid = session.session_id
        native = self.native.get(sid)
        try:
            if response := local_reply(self.app, user_text):
                await self._emit_text_chunk(sid, response)
                await self._reply(req_id, {"stopReason": "end_turn"})
                return
            local_prompt = user_text
            user_text = prompt_for_agent(local_prompt, session, native)
            private_ids: list[str] = []
            if attachments:
                use_private = True
                attached = await format_attachments(
                    list(attachments),
                    lambda name, mime, data: self._upload_attachment(
                        client, sid, name, mime, data, private=use_private
                    ),
                    target_agent=session.target_agent,
                    private_ids=private_ids,
                )
                if attached:
                    user_text = f"{user_text}\n\n{attached}" if user_text else attached
            lines = user_text.splitlines()
            if session.group_key and len(lines) > 1 and lines[1].strip():
                clean_title = f"{lines[0]} {lines[1]}"[:80]
            else:
                clean_title = lines[0][:80] if lines else "MausBot ACP Turn"
            self._creating.add(session.session_id)
            task_id = await self._create_relay_task(
                client,
                session,
                user_text,
                title=clean_title,
                wake=native is None,
                attachment_ids=private_ids,
            )
            self._creating.discard(session.session_id)
            if session.session_id in self._cancel_requested:
                raise asyncio.CancelledError
            session.active_task_id = task_id
            await self.store.save_async(session.session_id)
            if native:
                try:
                    def current() -> ChatTools | None:
                        return None if sid in self._cancel_requested else self.native.get(sid)

                    turn = Turn(
                        self.base_url, self.token, session, task_id, self.timeout_sec, current,
                        prompt=local_prompt,
                    )
                    listener = await asyncio.wait_for(native.attach(turn), native.attach_timeout)
                except Exception:
                    logger.warning("Native roster unavailable for this turn")
                # A normal chat remains usable when native tools are unavailable.
                await self._post_when_up(client, sid, f"/api/tasks/{task_id}/dispatch")

            await self._send({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {"sessionId": session.session_id, "update": {
                    "sessionUpdate": "available_commands_update",
                    "availableCommands": _available_commands(session.target_agent),
                }},
            })
            progress = asyncio.create_task(
                self._progress(client, session.session_id, task_id, session.target_agent)
            )
            streamed: list[str] = []
            streamer = (
                asyncio.create_task(
                    self._stream(client, session.session_id, task_id, streamed)
                )
                if session.target_agent == "muse"
                else None
            )
            completed = None
            try:
                completed = await self._wait_relay_task(client, task_id)
            finally:
                progress.cancel()
                if streamer is not None:
                    streamer.cancel()
                    await asyncio.gather(progress, streamer, return_exceptions=True)
                else:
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
                if session.target_agent == "muse":
                    await self._push_muse_usage(client, session.session_id)
                answer = str(completed.get("result") or "")
                session.append_turn(user_text, answer)
                already = "".join(streamed)
                if not already:
                    await self._emit_text_chunk(session.session_id, answer)
                elif answer == already:
                    pass
                elif answer.startswith(already):
                    await self._emit_text_chunk(session.session_id, answer[len(already):])
                elif answer:
                    await self._emit_text_chunk(session.session_id, "\n\n" + answer)
            else:
                err = completed.get("error_message") or completed.get("result") or "Task failed"
                await self._emit_text_chunk(
                    session.session_id, f"[{session.target_agent} error] {err}"
                )

            await self._reply(req_id, {"stopReason": "end_turn"})
        except asyncio.CancelledError:
            self._cancel_requested.add(sid)
            if task_id and await self._cancel_relay_task(client, task_id) == GEMINI_NOT_STOPPED:
                await self._emit_text_chunk(sid, GEMINI_NOT_STOPPED)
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
            await self.store.save_async(session.session_id)

    def _bind_native(self, session: ACPSession, params: dict) -> None:
        self.native.pop(session.session_id, None)
        # The dedicated bot belongs to one agent only.
        own = session.target_agent == self.default_target
        access = Access(session.target_agent, self.bot_id if own else "", self.socket_path)
        if tools := connect_tools(params.get("mcpServers"), access):
            self.native[session.session_id] = tools

    async def handle_message(
        self, message: dict[str, Any], client: httpx.AsyncClient
    ) -> None:
        """Process a single incoming JSON-RPC 2.0 request or notification."""
        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params") or {}

        if method == "initialize":
            # OpenMausBot is the default. Other apps must not appear under its name.
            self.app = app_from_client(params.get("clientInfo"))
            await self._reply(
                req_id,
                {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "agentRelay-acp", "version": __version__},
                    "agentCapabilities": {
                        "loadSession": True,
                        "promptCapabilities": {
                            "image": True,
                            "audio": False,
                            "embeddedContext": True,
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
            session = await self.store.create_async(target_agent=self.default_target, cwd=cwd)
            self._bind_native(session, params)
            await self._reply(
                req_id,
                {
                    "sessionId": session.session_id,
                    "configOptions": _config_options(
                        session.target_agent, self.locked, session.reasoning_effort
                    ),
                },
            )
            return

        if method in {"session/load", "session/resume"}:
            session_id = str(params.get("sessionId", ""))
            session = await self.store.get_async(session_id)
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
            await self.store.save_async(session.session_id)
            self._bind_native(session, params)
            await self._reply(
                req_id,
                {
                    "sessionId": session.session_id,
                    "configOptions": _config_options(
                        session.target_agent, self.locked, session.reasoning_effort
                    ),
                },
            )
            return

        if method in {"session/set_config_option", "session/set_model"}:
            session_id = str(params.get("sessionId", ""))
            session = await self.store.get_async(session_id)
            if session is None:
                await self._reply_error(req_id, -32002, f"Session not found: {session_id}")
                return
            config_id = str(params.get("configId") or "").strip().lower()
            if method == "session/set_config_option" and config_id in {
                "thought_level",
                "reasoning_effort",
            }:
                raw_effort = str(params.get("value") or "").strip().lower()
                candidate = normalize_gemini_effort(raw_effort)
                if candidate is None:
                    await self._reply_error(
                        req_id, -32602, f"Unsupported reasoning effort: {raw_effort}"
                    )
                    return
                session.reasoning_effort = candidate
                await self.store.save_async(session.session_id)
                await self._reply(
                    req_id,
                    {
                        "configOptions": _config_options(
                            session.target_agent, self.locked, session.reasoning_effort
                        )
                    },
                )
                return
            candidate = str(params.get("value") or params.get("modelId") or "").strip().lower()
            if self.locked and candidate != self.default_target:
                await self._reply_error(
                    req_id, -32602, f"This bot is bound to {self.default_target}"
                )
                return
            if candidate in CHAT_AGENTS:
                session.target_agent = candidate
                await self.store.save_async(session.session_id)
            await self._reply(
                req_id,
                {
                    "configOptions": _config_options(
                        session.target_agent, self.locked, session.reasoning_effort
                    )
                },
            )
            return

        if method == "session/close":
            session_id = str(params.get("sessionId", ""))
            session = await self.store.get_async(session_id)
            if session is not None:
                self.native.pop(session_id, None)
                session.closed = True
                await self.store.save_async(session.session_id)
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
                    cancelled_id, _, _ = self._queues[session_id].popleft()
                    await self._reply(cancelled_id, {"stopReason": "cancelled"})
            elif (session := await self.store.get_async(session_id)) and session.active_task_id:
                await self._cancel_relay_task(client, session.active_task_id)
            if req_id is not None:
                await self._reply(req_id, {})
            return

        if method == "session/prompt":
            session_id = str(params.get("sessionId", ""))
            session = await self.store.get_async(session_id)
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

            user_text = message_text(params.get("prompt"))
            attachments = extract_attachments(params.get("prompt"))
            if not user_text and not attachments:
                await self._reply(req_id, {"stopReason": "end_turn"})
                return

            if req_id is not None:
                self._processed_requests.add(dedup_key)

            parts = user_text.split(maxsplit=1) if user_text else []
            if parts and parts[0] == "/status":
                await self._status(client, session, req_id)
                return

            if session.target_agent == "dots" and parts and parts[0] == "/steer":
                await self._steer(client, session, req_id, user_text[6:].strip())
                return

            if session.target_agent == "gemini" and parts and parts[0] == "/new":
                if session_id in self._inflight_prompts:
                    await self._emit_text_chunk(
                        session_id,
                        "⚠️ Wait for the current Gemini turn to finish "
                        "before starting a new conversation.",
                    )
                    await self._reply(req_id, {"stopReason": "end_turn"})
                    return
                session.thread_generation += 1
                session.history.clear()
                await self.store.save_async(session_id)
                if (len(parts) == 1 or not parts[1].strip()) and not attachments:
                    await self._emit_text_chunk(
                        session_id, "✨ Started a new Gemini conversation."
                    )
                    await self._reply(req_id, {"stopReason": "end_turn"})
                    return
                user_text = parts[1].strip() if len(parts) > 1 else ""

            queue = self._queues.setdefault(session_id, deque())
            queue.append((req_id, user_text, attachments))
            if session_id not in self._inflight_prompts:
                self._inflight_prompts[session_id] = asyncio.create_task(
                    self._drain(session, client)
                )
            return

        if req_id is not None:
            await self._reply_error(req_id, -32601, f"Method not found: {method}")

    async def _clean_daily(self) -> None:
        """Drop expired chat history and evict expired closed sessions daily."""
        while True:
            await self.store.clean_expired_async()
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

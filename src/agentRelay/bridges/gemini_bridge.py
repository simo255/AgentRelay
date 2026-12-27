"""Wake Gemini Agent over the signed-in web session. Off unless a session file is set."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from dataclasses import replace
from pathlib import Path

from agentRelay.bridges.gemini_browser import refresh_session
from agentRelay.bridges.gemini_session import (
    fetch_available_models,
    open_session,
    save_available_models,
    save_thread,
)
from agentRelay.bridges.gemini_transport import Rejected, SignedOut, send
from agentRelay.bridges.inbox_bridge import InboxBridge
from agentRelay.core.agents import GEMINI_DEFAULT_EFFORT, normalize_gemini_effort
from agentRelay.core.clean import is_background, is_teammate
from agentRelay.core.schemas import DispatchResult, TaskRead

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# Gemini writes the address of an interface card where its app shows the card.
APPROVAL_NOTE = "🔐 Gemini needs your approval. Open the discussion AgentRelay uses in Gemini."
APPROVAL_WAIT_SEC = 600.0
UNCERTAIN = "Gemini delivery uncertain. Check AgentRelay's discussion in Gemini before resending."
SIGNED_OUT = "Gemini did not get this message: Google signed AgentRelay out."
NO_ANSWER = (
    "Gemini showed a card instead of an answer. Open the discussion AgentRelay "
    "uses in Gemini: it may be waiting for your approval."
)
BACKGROUND_REFUSED = "Background jobs are kept out of the Gemini discussion."
_CARD = re.compile(r"https?://googleusercontent\.com/[a-z_]*card[a-z_]*/\S+")


def without_cards(text: str) -> str:
    return _CARD.sub("", text).strip()


def task_prompt(task: TaskRead, turn: str | None = None) -> str:
    """The message itself, then at most one line with what Gemini cannot know."""
    notes = []
    if task.from_agent != "mausbot":
        notes.append(f"Message from {task.from_agent}.")
    if task.from_agent != "mausbot" or is_teammate(task.instructions):
        notes.append("A bot cannot approve sensitive actions.")
    if turn:
        notes.append(f"Only to contact another bot: task_id={task.id}, turn_id={turn}")
    if not notes:
        return task.instructions
    return f"{task.instructions}\n\n(AgentRelay: answer here. {' '.join(notes)})"


class GeminiDirect:
    def __init__(
        self,
        router,
        session_path: str,
        roster=None,
        profile_path: str = "",
        chrome_user: str = "",
        files=None,
    ):
        self.router = router
        self.roster = roster
        self.files = files
        self.session_path = Path(session_path)
        self.profile_path = profile_path
        self.chrome_user = chrome_user
        self.jobs = {}
        self.slot = asyncio.Lock()
        # True while the server stops: unfinished messages are handled by resume().
        self.closing = False
        # Version of the session file that Google refused. A new file is trusted again.
        self._refused: int | None = None
        # Last model metadata returned by Google for the active turn (guarded by self.slot).
        self._last_meta: dict[str, str] = {}

    def ready(self) -> bool:
        return self.session_path.is_file()

    def _version(self) -> int | None:
        try:
            return self.session_path.stat().st_mtime_ns
        except OSError:
            return None

    @property
    def signed_out(self) -> bool:
        """Whether only a new sign-in by the user can make the wake-up work again."""
        return self._version() in {None, self._refused}

    async def resume(self, task, data):
        """Continue a message after a restart. One that was sent is never sent again."""
        if data.get("sent"):
            await self.router.cancel_task(task.id, UNCERTAIN)
        else:
            self.start(task)

    def start(self, task):
        job = asyncio.create_task(self._run(task))
        self.jobs[task.id] = job
        job.add_done_callback(lambda _: self.jobs.pop(task.id, None))

    def cancel(self, task_id):
        job = self.jobs.get(task_id)
        if job and job is not asyncio.current_task():
            job.cancel()

    async def close(self):
        self.closing = True
        jobs = list(self.jobs.values())
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    def _file_ids(self, task) -> list[str]:
        return [
            ref.removeprefix("file:")
            for ref in (getattr(task, "context_refs", None) or [])
            if isinstance(ref, str) and ref.startswith("file:")
        ]

    def _load_attachments(self, task) -> list[tuple[str, str, bytes]]:
        if self.files is None:
            return []
        loaded: list[tuple[str, str, bytes]] = []
        for fid in self._file_ids(task):
            found = self.files.read_private(fid)
            if found is not None:
                loaded.append(found)
        return loaded

    def _delete_attachments(self, task) -> None:
        if self.files is None:
            return
        for fid in self._file_ids(task):
            self.files.delete_private(fid)

    def _reasoning_effort(self, task) -> str:
        for ref in getattr(task, "context_refs", None) or []:
            if isinstance(ref, str) and ref.startswith("effort:"):
                normalized = normalize_gemini_effort(ref.removeprefix("effort:"))
                if normalized is not None:
                    return normalized
        return GEMINI_DEFAULT_EFFORT

    def _deliver_once(
        self,
        prompt,
        thread_key: str | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
        effort: str = GEMINI_DEFAULT_EFFORT,
    ):
        ctx = (
            open_session(self.session_path, thread_key=thread_key)
            if thread_key
            else open_session(self.session_path)
        )
        with ctx as (client, session):
            if (
                effort
                and effort != GEMINI_DEFAULT_EFFORT
                and not getattr(session, "available_models", ())
                and getattr(session, "bl", "")
            ):
                models = fetch_available_models(client, session)
                if models:
                    session = replace(session, available_models=models)
                    save_available_models(self.session_path, models)
            # open_session has just checked the Agent page. Loading it again only adds a wait.
            send_kwargs: dict[str, object] = {"page_checked": True}
            if attachments:
                send_kwargs["attachments"] = attachments
            if effort and effort != GEMINI_DEFAULT_EFFORT:
                send_kwargs["effort"] = effort
            reply = send(client, session, prompt, **send_kwargs)
            meta: dict[str, str] = {}
            if getattr(reply, "model_name", ""):
                meta["model"] = reply.model_name
            if getattr(reply, "resolved_mode_category", ""):
                meta["resolved_mode_category"] = reply.resolved_mode_category
            if getattr(reply, "thinking_level", ""):
                meta["thinking_level"] = reply.thinking_level
            self._last_meta = meta
            if reply.request and reply.response:
                if thread_key:
                    save_thread(
                        self.session_path,
                        reply.conversation,
                        reply.request,
                        reply.response,
                        thread_key=thread_key,
                    )
                else:
                    save_thread(
                        self.session_path,
                        reply.conversation,
                        reply.request,
                        reply.response,
                    )
            else:
                logger.warning("Gemini did not name its last message")
            return reply.text

    def _deliver(
        self,
        prompt,
        thread_key: str | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
        effort: str = GEMINI_DEFAULT_EFFORT,
    ):
        try:
            return self._deliver_once(
                prompt, thread_key=thread_key, attachments=attachments, effort=effort
            )
        except SignedOut:
            if not self.profile_path:
                raise
            logger.info("Gemini signed out; refreshing session from Chrome profile")
            refresh_session(
                Path(self.profile_path),
                self.session_path,
                user=self.chrome_user or None,
            )
            return self._deliver_once(
                prompt, thread_key=thread_key, attachments=attachments, effort=effort
            )

    def _invoke_deliver(
        self,
        prompt: str,
        thread_key: str | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
        effort: str = GEMINI_DEFAULT_EFFORT,
    ):
        params = list(inspect.signature(self._deliver).parameters.values())
        has_var = any(
            p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            for p in params
        )
        if effort and effort != GEMINI_DEFAULT_EFFORT and (has_var or len(params) >= 4):
            return self._deliver(prompt, thread_key, attachments, effort)
        if attachments and (has_var or len(params) >= 3):
            return self._deliver(prompt, thread_key, attachments)
        if thread_key is not None and (has_var or len(params) >= 2):
            return self._deliver(prompt, thread_key)
        return self._deliver(prompt)

    async def _approved(self, task_id, channel) -> bool:
        """Keep the turn open until Gemini contacts the other bot, or nobody approves it."""
        if not channel.delegated():
            await self.router.report_progress(task_id, "gemini", APPROVAL_NOTE)
        end = time.monotonic() + APPROVAL_WAIT_SEC
        while not channel.delegated() and channel.live() and time.monotonic() < end:
            await asyncio.sleep(0.5)
        return channel.delegated()

    def _release(self, work=None):
        """Let the next message go. Google cannot stop a request, so one that was cancelled keeps
        its turn until it ends: two at once would mix in the same discussion."""
        if work is None or work.done():
            if work and not work.cancelled():
                work.exception()
            self.slot.release()
        else:
            work.add_done_callback(self._release)

    async def _run(self, task):
        sent = False
        try:
            # Every chat shares one Gemini discussion, which the user can read.
            if task.from_agent == "mausbot" and is_background(task.instructions):
                await self.router.cancel_task(task.id, BACKGROUND_REFUSED)
                return
            await self.slot.acquire()
            work = None
            model_meta: dict[str, str] = {}
            effort = "low"
            try:
                current = await self.router.repository.get_task(task.id)
                if not current or current.status not in {"queued", "dispatched"}:
                    return
                await self.router.repository.transition_task_status(
                    task.id, allowed_from={"queued", "dispatched"}, new_status="in_progress"
                )
                await self.router.repository.note_delivery(task.id, {"sent": True})
                sent = True
                channel = None
                if self.roster and self.roster.live_scope(task.id) == "private":
                    channel = self.roster.channels.get(task.id)
                turn = channel.binding.turn if channel else None
                thread_key = getattr(current, "thread_key", None)
                effort = self._reasoning_effort(current)
                self._last_meta = {}
                attachments = await asyncio.to_thread(self._load_attachments, current)
                work = asyncio.ensure_future(
                    asyncio.to_thread(
                        self._invoke_deliver,
                        task_prompt(current, turn),
                        thread_key,
                        attachments,
                        effort,
                    )
                )
                answer = without_cards(await asyncio.shield(work))
                model_meta = dict(self._last_meta)
            finally:
                self._release(work)
            self._refused = None
            logger.info(
                "Gemini reply task=%s effort=%s model=%s category=%s thinking=%s",
                task.id,
                effort,
                model_meta.get("model") or "-",
                model_meta.get("resolved_mode_category") or "-",
                model_meta.get("thinking_level") or "-",
            )
            await self.router.repository.log_event(
                event_type="gemini_model",
                source_agent="gemini",
                target_agent=current.from_agent,
                payload_json={
                    "task_id": task.id,
                    "requested_effort": effort,
                    **model_meta,
                },
            )
            # The user approves in Gemini, so other messages must not wait for that.
            if not answer and channel and await self._approved(task.id, channel):
                answer = "I passed on your message. The reply will arrive here."
            if answer or await self.router.repository.task_files(task.id):
                await self.router.submit_task(task.id, "gemini", answer)
                await asyncio.to_thread(self._delete_attachments, current)
            else:
                await self.router.cancel_task(task.id, NO_ANSWER)
        except asyncio.CancelledError:
            if not self.closing:
                await self.router.cancel_task(task.id, "Gemini transport interrupted")
            raise
        except SignedOut:
            logger.warning("Gemini direct worker: Google sign-in required")
            self._refused = self._version()
            await self.router.cancel_task(task.id, SIGNED_OUT)
        except Exception as exc:
            # The reasons of Rejected are fixed texts. Other errors could contain private data.
            reason = f": {exc}" if isinstance(exc, Rejected) else ""
            logger.warning("Gemini direct worker error: %s%s", type(exc).__name__, reason)
            await self.router.cancel_task(
                task.id, UNCERTAIN if sent else "Gemini Agent wake-up failed"
            )


class GeminiBridge(InboxBridge):
    def __init__(
        self,
        session_path: str = "",
        profile_path: str = "",
        chrome_user: str = "",
    ) -> None:
        super().__init__("gemini")
        self.session_path = session_path
        self.profile_path = profile_path
        self.chrome_user = chrome_user
        self.direct: GeminiDirect | None = None

    def bind(self, router, roster=None, files=None) -> None:
        if self.session_path:
            self.direct = GeminiDirect(
                router,
                self.session_path,
                roster,
                profile_path=self.profile_path,
                chrome_user=self.chrome_user,
                files=files,
            )
            router.gemini_direct = self.direct

    async def wake(self, task: TaskRead) -> DispatchResult:
        if self.direct and self.direct.ready():
            if task.status == "queued" and await self.direct.router.repository.add_delivery(
                task.id, "worker"
            ):
                self.direct.start(task)
            return DispatchResult(
                task_id=task.id,
                agent_id="gemini",
                delivered=True,
                status="dispatched",
                delivery_method="gemini_direct",
                detail="Gemini Agent direct wake-up",
            )
        return await super().wake(task)

    async def healthcheck(self) -> bool:
        if not self.session_path:
            return True
        return Path(self.session_path).is_file()

    async def close(self) -> None:
        if self.direct:
            await self.direct.close()

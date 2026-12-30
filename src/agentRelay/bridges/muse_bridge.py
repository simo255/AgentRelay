"""Muse reads its inbox over MCP. Optionally, wake its sleeping computer first.

The wake-up is the private call of the muse.ai web page, made with the user's own login.
Meta does not document it and can change or refuse it at any time, so it is off by default.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx

from agentRelay.bridges.inbox_bridge import InboxBridge
from agentRelay.core.schemas import DispatchResult, TaskRead

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

ORIGIN = "https://muse.ai"
TIMEOUT_SEC = 10.0
# An awake Muse polls /wake/muse every 10 seconds, and needs about as long to wake up.
AWAKE_SEC = 20.0
# No poll this long after a successful wake-up means that its watch no longer runs.
ANSWER_SEC = 120.0
QUOTA_SEC = 1800.0
QUOTA_RETRY_SEC = 300.0


class MuseBridge(InboxBridge):
    def __init__(
        self,
        session_path: str = "",
        browser_venv: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__("muse")
        self.session_path = session_path
        self.browser_venv = browser_venv
        self._client: httpx.AsyncClient | None = client
        self._owns_client = client is None
        self.worker: asyncio.Task | None = None
        self.idle_timer: asyncio.TimerHandle | None = None
        self.pending: Callable[[], Awaitable[bool]]
        # Set by the application: time.monotonic() of the last poll, if any.
        self.last_poll: Callable[[], float | None] = lambda: None
        self.woken_at: float | None = None
        # True when the last wake-up failed in a way that only the user can fix.
        self.refused = False
        # True from the moment Muse reports no quota left, until its next reply.
        self.out_of_credits = False
        # Last successful usage snapshot. Refreshed at most every 30 minutes, after a Muse turn
        # or when the dashboard is opened.
        self.quota: dict | None = None
        self.quota_due = 0.0
        self.quota_reader: asyncio.Task | None = None
        self.quota_bundle = ""
        self._quota_lock = asyncio.Lock()

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=TIMEOUT_SEC)
            self._owns_client = True
        return self._client

    @property
    def retry_wake(self) -> bool:
        return not self.refused

    def can_wake(self) -> bool:
        """Whether a sleeping Muse should open a new message quickly."""
        if not self.session_path or self.refused or not Path(self.session_path).is_file():
            return False
        if self.woken_at is None or time.monotonic() - self.woken_at < ANSWER_SEC:
            return True
        return (self.last_poll() or 0.0) >= self.woken_at

    def _session(self) -> tuple[str, str]:
        """Read the file at each call, so that a new login needs no restart."""
        values = {}
        for line in Path(self.session_path).read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            values[key.strip().lower()] = value.strip()
        vm_id, cookie = values.get("vm_id", ""), values.get("cookie", "")
        # The error never includes the values.
        if not vm_id or not cookie or not cookie.isascii() or not cookie.isprintable():
            raise ValueError("vm_id or cookie is missing or malformed")
        return vm_id, cookie

    async def wake(self, task: TaskRead) -> DispatchResult:
        # The Muse prompt ignores every other task, so waking it would be useless.
        from_chat = task.from_agent == "mausbot" and not task.notify_origin
        fallback = "muse_peer_fallback" in task.context_refs
        if not self.session_path or not (from_chat or fallback):
            return await super().wake(task)
        if self.browser_venv:
            if self.worker is None or self.worker.done():
                self.worker = asyncio.create_task(self._watch_browser())
            return await super().wake(task)
        recent = max(self.last_poll() or 0.0, self.woken_at or 0.0)
        if recent and time.monotonic() - recent < AWAKE_SEC:
            return await super().wake(task)

        try:
            vm_id, cookie = self._session()
        except (OSError, ValueError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) else str(exc)
            return self._failed(task, f"Muse session file: {reason}", refused=True)
        try:
            client = self._get_client()
            response = await client.post(
                f"{ORIGIN}/api/hatch/vm/wake",
                json={"vm_id": vm_id, "retry_count": 0},
                headers={"Cookie": cookie, "Origin": ORIGIN},
            )
        except httpx.HTTPError as exc:
            return self._failed(task, f"muse.ai unreachable: {type(exc).__name__}", refused=False)
        code = response.status_code
        if code != 200:
            # A redirect leads to the sign-in page. Only these others can succeed later.
            return self._failed(
                task, f"muse.ai answered HTTP {code}", refused=code != 429 and code < 500
            )

        self.refused = False
        self.woken_at = time.monotonic()
        return DispatchResult(
            task_id=task.id,
            agent_id=self.agent_id,
            delivered=True,
            status="dispatched",
            delivery_method="muse_wake",
            detail="Asked muse.ai to wake Muse",
        )

    def polled(self) -> None:
        if not self.browser_venv:
            return
        if self.idle_timer is None:
            logger.info("Muse: polling active")
        else:
            self.idle_timer.cancel()
        self.idle_timer = asyncio.get_running_loop().call_later(35, self._idle)

    def _idle(self) -> None:
        self.idle_timer = None
        logger.info("Muse: no poll for 35 seconds")

    async def close(self) -> None:
        if self.idle_timer:
            self.idle_timer.cancel()
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        if self.quota_reader and not self.quota_reader.done():
            self.quota_reader.cancel()
            await asyncio.gather(self.quota_reader, return_exceptions=True)
        if self._client is not None and self._owns_client and not self._client.is_closed:
            await self._client.aclose()
        if self._owns_client:
            self._client = None

    def refresh_quota_soon(self) -> None:
        """Read the usage in the background: it can take 50 seconds, and a page must not wait."""
        if self.quota_reader is None or self.quota_reader.done():
            self.quota_reader = asyncio.create_task(self.refresh_quota())

    async def refresh_quota(self) -> None:
        """Read Muse usage at most every 30 minutes. A failed read keeps the last snapshot."""
        if not self.session_path or not self.quota_bundle:
            return
        async with self._quota_lock:
            if time.monotonic() < self.quota_due:
                return
            # Set first, so that a failed read is not repeated at once.
            self.quota_due = time.monotonic() + QUOTA_RETRY_SEC
            snapshot = await self._read_quota()
            if snapshot is None:
                return
            self.quota = snapshot
            self.quota_due = time.monotonic() + QUOTA_SEC
            if snapshot.get("percent", 0) >= 100 or snapshot.get("status") == "EXHAUSTED":
                self.out_of_credits = True
            elif snapshot.get("percent", 0) < 100:
                self.out_of_credits = False

    async def _read_quota(self) -> dict | None:
        bundle = Path(self.quota_bundle)
        if not bundle.is_absolute() or not bundle.is_file():
            return None
        try:
            _, cookie = self._session()
        except (OSError, ValueError):
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                "systemd-run", "--quiet", "--pipe", "--wait", "--collect",
                "-p", "DynamicUser=yes", "-p", "PrivateTmp=yes", "-p", "ProtectHome=yes",
                "-p", "MemoryMax=192M", "-p", "RuntimeMaxSec=45", "-p", "NoNewPrivileges=yes",
                "/usr/bin/node", str(bundle),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            logger.warning("Muse quota read cannot start: %s", exc.strerror)
            return None
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate((json.dumps({"cookie": cookie}) + "\n").encode()), 50
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            logger.warning("Muse quota read timed out")
            return None
        if proc.returncode:
            logger.warning("Muse quota read failed")
            return None
        try:
            data = json.loads(stdout.decode() or "null")
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("percent"), int):
            return None
        percent = max(0, min(100, data["percent"]))
        reset = data.get("reset")
        return {
            "percent": percent,
            "reset": reset if isinstance(reset, (int, float)) else None,
            "plan": data["plan"] if isinstance(data.get("plan"), str) else None,
            "status": data["status"] if isinstance(data.get("status"), str) else None,
            "topup": data["topup"] if isinstance(data.get("topup"), (int, float)) else None,
            "topup_label": (
                data["topup_label"] if isinstance(data.get("topup_label"), str) else None
            ),
        }

    async def _watch_browser(self) -> None:
        """Share one client across a burst. A recent poll may precede sleep."""
        try:
            for delay in (0, 5):
                await asyncio.sleep(delay)
                while True:
                    age = time.monotonic() - (self.last_poll() or -AWAKE_SEC)
                    if age >= AWAKE_SEC:
                        break
                    await asyncio.sleep(AWAKE_SEC - age)
                    if not await self.pending():
                        return
                if not await self.pending():
                    return
                self.woken_at = time.monotonic()
                self.refused = False
                logger.info("Muse: opening isolated client")
                await self._browser_once()
                if self.refused:
                    logger.warning("Muse: client login or VM mismatch")
                    return
                if (self.last_poll() or 0) > self.woken_at or not await self.pending():
                    logger.info("Muse: polling resumed or inbox cleared")
                    return
            logger.warning("Muse: no poll after two client launches")
        except Exception as exc:
            logger.warning("Muse client failed: %s", type(exc).__name__)

    async def _browser_once(self) -> None:
        try:
            session = self._session()
        except (OSError, ValueError):
            self.refused = True
            return
        root = Path(self.browser_venv).resolve()
        proc = await asyncio.create_subprocess_exec(
            "systemd-run", "--quiet", "--pipe", "--wait", "--collect",
            "-p", "DynamicUser=yes", "-p", "PrivateTmp=yes", "-p", "MemoryMax=650M",
            "-p", "RuntimeMaxSec=70", f"--setenv=PLAYWRIGHT_BROWSERS_PATH={root}/browsers",
            str(root / "bin/python"), str(Path(__file__).with_name("muse_browser.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            proc.stdin.write((json.dumps(session) + "\n").encode())
            await proc.stdin.drain()
            async with asyncio.timeout(75):
                while proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), 2)
                    except TimeoutError:
                        if (self.last_poll() or 0) > self.woken_at:
                            break
        finally:
            proc.stdin.close()
            await proc.wait()
        output = (await proc.stdout.read()).splitlines()
        self.refused = b"login required" in output
        logger.info("Muse client exit=%s wake_accepted=%s", proc.returncode, b"wake 200" in output)

    def _failed(self, task: TaskRead, detail: str, refused: bool) -> DispatchResult:
        self.refused = refused
        logger.warning("Muse wake-up failed: %s", detail)
        return DispatchResult(
            task_id=task.id,
            agent_id=self.agent_id,
            delivered=False,
            status="queued",
            delivery_method="muse_queue_fallback",
            detail=detail,
        )

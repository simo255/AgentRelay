"""Persistent session and conversational continuity store for the ACP Gateway."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from agentRelay.core.agents import GEMINI_EFFORT_VALUES

logger = logging.getLogger(__name__)

MAX_HISTORY_TURNS = 10
MAX_REQUEST_KEYS = 200
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass
class ACPSession:
    """State for a single ACP conversation session."""

    session_id: str
    target_agent: str
    cwd: str = ""
    closed: bool = False
    history: list[dict[str, str]] = field(default_factory=list)
    processed_request_keys: list[str] = field(default_factory=list)
    active_task_id: str | None = None
    updated_at: float = field(default_factory=time.time)
    group_key: str = ""
    group_name: str = ""
    thread_generation: int = 0
    reasoning_effort: str = "default"

    def __setattr__(self, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if not name.startswith("_"):
            self._notify_dirty()

    def _notify_dirty(self) -> None:
        cb: Callable[[str], None] | None = self.__dict__.get("_on_dirty")
        if cb is not None:
            cb(self.session_id)

    def append_turn(self, user_text: str, assistant_text: str) -> None:
        """Record a completed turn, bounded to MAX_HISTORY_TURNS pairs."""
        scope = {"group": self.group_key} if self.group_key else {}
        self.history.append({"role": "user", "text": user_text, **scope})
        self.history.append({"role": "assistant", "text": assistant_text, **scope})
        self.updated_at = time.time()
        max_items = MAX_HISTORY_TURNS * 2
        if len(self.history) > max_items:
            self.history = self.history[-max_items:]
        self._notify_dirty()

    def has_processed(self, key: str) -> bool:
        return key in self.processed_request_keys

    def mark_processed(self, key: str) -> None:
        if key not in self.processed_request_keys:
            self.processed_request_keys.append(key)
            if len(self.processed_request_keys) > MAX_REQUEST_KEYS:
                self.processed_request_keys = self.processed_request_keys[-MAX_REQUEST_KEYS:]
            self._notify_dirty()


def _session_to_dict(session: ACPSession) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "target_agent": session.target_agent,
        "cwd": session.cwd,
        "closed": session.closed,
        "history": [dict(h) for h in session.history],
        "processed_request_keys": list(session.processed_request_keys),
        "active_task_id": session.active_task_id,
        "updated_at": session.updated_at,
        "group_key": session.group_key,
        "group_name": session.group_name,
        "thread_generation": session.thread_generation,
        "reasoning_effort": session.reasoning_effort,
    }


def _parse_session(item: dict[str, Any], now: float) -> ACPSession | None:
    sid = str(item.get("session_id", ""))
    if not sid:
        return None
    raw_effort = str(item.get("reasoning_effort") or "default").strip().lower()
    reasoning_effort = raw_effort if raw_effort in GEMINI_EFFORT_VALUES else "default"
    return ACPSession(
        session_id=sid,
        target_agent=str(item.get("target_agent", "dots")),
        cwd=str(item.get("cwd", "")),
        closed=bool(item.get("closed", False)),
        history=[
            {
                "role": str(h["role"]),
                "text": str(h["text"]),
                **({"group": str(h["group"])} if h.get("group") else {}),
            }
            for h in item.get("history", [])
            if isinstance(h, dict) and "role" in h and "text" in h
        ],
        processed_request_keys=[str(k) for k in item.get("processed_request_keys", [])],
        active_task_id=item.get("active_task_id"),
        updated_at=float(item.get("updated_at") or now),
        group_key=str(item.get("group_key") or ""),
        group_name=str(item.get("group_name") or ""),
        thread_generation=max(0, int(item.get("thread_generation") or 0)),
        reasoning_effort=reasoning_effort,
    )


def _derive_paths(path: str | Path | None) -> tuple[Path | None, Path | None]:
    """Derive (sessions_dir, legacy_file_path) from the configured path."""
    if not path:
        return None, None
    p = Path(path)
    if p.suffix:
        return p.with_suffix(""), p
    if p.is_file():
        return p.with_name(f"{p.name}_sessions"), p
    return p, None


class ACPSessionStore:
    """Disk-persisted ACP session store using one atomic JSON file per session."""

    def __init__(self, path: str | Path | None = None, retention_days: int = 0) -> None:
        self._path = Path(path) if path else None
        self._dir, self._legacy_path = _derive_paths(path)
        self._retention_sec = retention_days * 86400
        self.sessions: dict[str, ACPSession] = {}
        self._dirty: set[str] = set()
        self._file_locks: dict[str, threading.Lock] = {}
        self._file_locks_guard = threading.Lock()
        self._async_locks: dict[str, asyncio.Lock] = {}
        self._load()

    @property
    def sessions_dir(self) -> Path | None:
        return self._dir

    def _mark_dirty(self, session_id: str) -> None:
        self._dirty.add(session_id)

    def _attach(self, session: ACPSession) -> ACPSession:
        object.__setattr__(session, "_on_dirty", self._mark_dirty)
        return session

    def _get_file_lock(self, session_id: str) -> threading.Lock:
        with self._file_locks_guard:
            lock = self._file_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._file_locks[session_id] = lock
            return lock

    def _get_async_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._async_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._async_locks[session_id] = lock
        return lock

    def _session_path(self, session_id: str) -> Path | None:
        if self._dir is None or not session_id:
            return None
        if _SAFE_SESSION_ID_RE.fullmatch(session_id) and session_id not in {".", ".."}:
            filename = f"{session_id}.json"
        else:
            digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
            filename = f"id_{digest}.json"
        return self._dir / filename

    def _ensure_dir(self) -> None:
        if self._dir is None:
            return
        self._dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(self._dir, 0o700)

    def _write_session_file(self, session_id: str, payload: dict[str, Any]) -> None:
        target = self._session_path(session_id)
        if target is None:
            return
        with self._get_file_lock(session_id):
            self._ensure_dir()
            tmp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
            try:
                with tmp.open("x", encoding="utf-8") as out:
                    if os.name != "nt":
                        os.fchmod(out.fileno(), 0o600)
                    json.dump(payload, out)
                tmp.replace(target)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise

    def _delete_session_file(self, session_id: str) -> None:
        target = self._session_path(session_id)
        if target is None:
            return
        with self._get_file_lock(session_id):
            try:
                target.unlink(missing_ok=True)
            except Exception as exc:
                logger.warning("Failed to delete ACP session %s: %s", target, exc)

    def _load_session_file(self, session_id: str) -> ACPSession | None:
        target = self._session_path(session_id)
        if target is None or not target.is_file():
            return None
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load ACP session from %s: %s", target, exc)
            return None
        if not isinstance(raw, dict):
            return None
        return _parse_session(raw, time.time())

    def _load(self) -> None:
        now = time.time()
        if self._legacy_path and self._legacy_path.is_file():
            # Older Linux gateways take this lock around each read/modify/replace.
            with self._legacy_path.with_suffix(".lock").open("a") as lock:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX)
                self._migrate_legacy(now)
        if self._dir and self._dir.is_dir():
            for file_path in sorted(self._dir.glob("*.json")):
                try:
                    raw = json.loads(file_path.read_text(encoding="utf-8"))
                except Exception as exc:
                    logger.warning("Failed to load ACP session from %s: %s", file_path, exc)
                    continue
                if not isinstance(raw, dict):
                    continue
                session = _parse_session(raw, now)
                if session is not None:
                    self.sessions[session.session_id] = self._attach(session)
        if self._retention_sec > 0:
            self.clean_expired()

    def _migrate_legacy(self, now: float) -> None:
        """Import sessions from a legacy single-file sessions.json into per-session files once."""
        if not self._legacy_path or not self._legacy_path.is_file():
            return
        try:
            raw = json.loads(self._legacy_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load legacy ACP sessions from %s: %s", self._legacy_path, exc)
            return
        if not isinstance(raw, dict):
            return
        cutoff = now - self._retention_sec if self._retention_sec > 0 else 0.0
        if not isinstance(raw.get("sessions"), list):
            return
        migrated_ok = True
        for item in raw["sessions"]:
            if not isinstance(item, dict):
                migrated_ok = False
                continue
            session = _parse_session(item, now)
            if session is None:
                migrated_ok = False
                continue
            if cutoff and session.updated_at < cutoff:
                if session.closed:
                    continue
                session.history = []
            # An older gateway may recreate the single file after initial migration.
            current = self._load_session_file(session.session_id)
            if current is not None:
                if current == session:
                    continue
                if current.updated_at >= session.updated_at:
                    self._archive_session(session)
                    continue
                if session.history[:len(current.history)] != current.history:
                    # Keep both branches when neither history extends the other.
                    self._archive_session(current)
            try:
                self._write_session_file(session.session_id, _session_to_dict(session))
            except Exception as exc:
                logger.warning(
                    "Failed to migrate ACP session %s from %s: %s",
                    session.session_id,
                    self._legacy_path,
                    exc,
                )
                migrated_ok = False
                continue
            self.sessions[session.session_id] = self._attach(session)
        if migrated_ok:
            try:
                self._legacy_path.unlink(missing_ok=True)
            except Exception as exc:
                logger.warning(
                    "Failed to remove migrated legacy file %s: %s", self._legacy_path, exc
                )

    def _archive_path(self) -> Path:
        assert self._dir is not None
        self._ensure_dir()
        return self._dir / f"migration-{uuid4().hex}.bak"

    def _archive_session(self, session: ACPSession) -> None:
        archive = self._archive_path()
        with archive.open("x", encoding="utf-8") as out:
            if os.name != "nt":
                os.fchmod(out.fileno(), 0o600)
            json.dump(_session_to_dict(session), out)

    def _apply_retention_to_session(self, session: ACPSession, cutoff: float) -> bool:
        """Apply retention to one session. Returns True if the session should be evicted."""
        if not cutoff or session.updated_at >= cutoff:
            return False
        if session.closed:
            return True
        if session.history:
            session.history = []
        return False

    def _evict_from_memory(self, session_id: str) -> None:
        self.sessions.pop(session_id, None)
        self._dirty.discard(session_id)
        self._async_locks.pop(session_id, None)
        with self._file_locks_guard:
            self._file_locks.pop(session_id, None)

    def save(self, session_id: str | None = None) -> None:
        """Persist dirty session(s) atomically to disk."""
        if self._dir is None:
            if session_id is not None:
                self._dirty.discard(session_id)
            else:
                self._dirty.clear()
            return
        targets = [session_id] if session_id is not None else list(self._dirty)
        if not targets:
            return
        cutoff = time.time() - self._retention_sec if self._retention_sec > 0 else 0.0
        for sid in targets:
            session = self.sessions.get(sid)
            if session is None:
                self._dirty.discard(sid)
                continue
            if self._apply_retention_to_session(session, cutoff):
                self._delete_session_file(sid)
                self._evict_from_memory(sid)
                continue
            payload = _session_to_dict(session)
            self._dirty.discard(sid)
            try:
                self._write_session_file(sid, payload)
            except Exception as exc:
                self._dirty.add(sid)
                logger.warning("Failed to save ACP session %s: %s", sid, exc)

    async def save_async(self, session_id: str | None = None) -> None:
        """Persist dirty session(s) atomically off the asyncio event loop."""
        if self._dir is None:
            if session_id is not None:
                self._dirty.discard(session_id)
            else:
                self._dirty.clear()
            return
        targets = [session_id] if session_id is not None else list(self._dirty)
        if not targets:
            return
        cutoff = time.time() - self._retention_sec if self._retention_sec > 0 else 0.0
        for sid in targets:
            async with self._get_async_lock(sid):
                session = self.sessions.get(sid)
                if session is None:
                    self._dirty.discard(sid)
                    continue
                if self._apply_retention_to_session(session, cutoff):
                    self.sessions.pop(sid, None)
                    self._dirty.discard(sid)
                    await asyncio.to_thread(self._delete_session_file, sid)
                    self._async_locks.pop(sid, None)
                    with self._file_locks_guard:
                        self._file_locks.pop(sid, None)
                    continue
                payload = _session_to_dict(session)
                self._dirty.discard(sid)
                try:
                    await asyncio.to_thread(self._write_session_file, sid, payload)
                except Exception as exc:
                    self._dirty.add(sid)
                    logger.warning("Failed to save ACP session %s: %s", sid, exc)

    def _clean_unloaded_on_disk(self, cutoff: float, known_ids: set[str]) -> int:
        """Scan session files not cached in memory and apply retention/eviction."""
        if self._dir is None or not self._dir.is_dir():
            return 0
        affected = 0
        now = time.time()
        for archive in self._dir.glob("migration-*.bak"):
            try:
                if archive.stat().st_mtime < cutoff:
                    archive.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to expire migration backup: %s", exc)
        for file_path in list(self._dir.glob("*.json")):
            try:
                raw = json.loads(file_path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed to read ACP session %s during cleanup: %s", file_path, exc)
                continue
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("session_id", ""))
            if not sid or sid in known_ids:
                continue
            updated_at = float(raw.get("updated_at") or now)
            if updated_at >= cutoff:
                continue
            if raw.get("closed"):
                self._delete_session_file(sid)
                affected += 1
            elif raw.get("history"):
                raw["history"] = []
                raw["updated_at"] = updated_at
                try:
                    self._write_session_file(sid, raw)
                    affected += 1
                except Exception as exc:
                    logger.warning("Failed to update expired ACP session %s: %s", sid, exc)
        return affected

    def clean_expired(self) -> int:
        """Clear history on expired open sessions and evict expired closed session files."""
        self.save()
        if self._retention_sec <= 0:
            return 0
        cutoff = time.time() - self._retention_sec
        affected = 0
        for sid, session in list(self.sessions.items()):
            if session.updated_at < cutoff:
                if session.closed:
                    self._delete_session_file(sid)
                    self._evict_from_memory(sid)
                    affected += 1
                elif session.history:
                    session.history = []
                    self.save(sid)
                    affected += 1
        affected += self._clean_unloaded_on_disk(cutoff, set(self.sessions.keys()))
        return affected

    async def clean_expired_async(self) -> int:
        """Run retention cleanup off the asyncio event loop."""
        await self.save_async()
        if self._retention_sec <= 0:
            return 0
        cutoff = time.time() - self._retention_sec
        affected = 0
        for sid, session in list(self.sessions.items()):
            if session.updated_at < cutoff:
                if session.closed:
                    async with self._get_async_lock(sid):
                        current = self.sessions.get(sid)
                        if current is not None and current.closed and current.updated_at < cutoff:
                            self.sessions.pop(sid, None)
                            self._dirty.discard(sid)
                            await asyncio.to_thread(self._delete_session_file, sid)
                            self._async_locks.pop(sid, None)
                            with self._file_locks_guard:
                                self._file_locks.pop(sid, None)
                            affected += 1
                elif session.history:
                    session.history = []
                    await self.save_async(sid)
                    affected += 1
        affected += await asyncio.to_thread(
            self._clean_unloaded_on_disk, cutoff, set(self.sessions.keys())
        )
        return affected

    def create(self, target_agent: str, cwd: str = "") -> ACPSession:
        """Create and persist a new ACP session."""
        session_id = f"acp_{uuid4().hex[:16]}"
        session = self._attach(
            ACPSession(session_id=session_id, target_agent=target_agent, cwd=cwd)
        )
        self.sessions[session_id] = session
        self._dirty.add(session_id)
        self.save(session_id)
        return session

    async def create_async(self, target_agent: str, cwd: str = "") -> ACPSession:
        """Create and persist a new ACP session off the asyncio event loop."""
        session_id = f"acp_{uuid4().hex[:16]}"
        session = self._attach(
            ACPSession(session_id=session_id, target_agent=target_agent, cwd=cwd)
        )
        self.sessions[session_id] = session
        self._dirty.add(session_id)
        await self.save_async(session_id)
        return session

    def get(self, session_id: str) -> ACPSession | None:
        session = self.sessions.get(session_id)
        if session is not None:
            return session
        loaded = self._load_session_file(session_id)
        if loaded is not None:
            self.sessions[session_id] = self._attach(loaded)
        return loaded

    async def get_async(self, session_id: str) -> ACPSession | None:
        session = self.sessions.get(session_id)
        if session is not None:
            return session
        loaded = await asyncio.to_thread(self._load_session_file, session_id)
        if loaded is not None:
            existing = self.sessions.get(session_id)
            if existing is not None:
                return existing
            self.sessions[session_id] = self._attach(loaded)
        return loaded

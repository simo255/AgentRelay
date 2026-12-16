"""Persistent session and conversational continuity store for the ACP Gateway."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import uuid4

logger = logging.getLogger(__name__)

VALID_TARGETS = ("dots", "duet", "gemini", "muse")
MAX_HISTORY_TURNS = 10
MAX_REQUEST_KEYS = 200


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

    def append_turn(self, user_text: str, assistant_text: str) -> None:
        """Record a completed turn, bounded to MAX_HISTORY_TURNS pairs."""
        self.history.append({"role": "user", "text": user_text})
        self.history.append({"role": "assistant", "text": assistant_text})
        self.updated_at = time.time()
        max_items = MAX_HISTORY_TURNS * 2
        if len(self.history) > max_items:
            self.history = self.history[-max_items:]

    def has_processed(self, key: str) -> bool:
        return key in self.processed_request_keys

    def mark_processed(self, key: str) -> None:
        if key not in self.processed_request_keys:
            self.processed_request_keys.append(key)
            if len(self.processed_request_keys) > MAX_REQUEST_KEYS:
                self.processed_request_keys = self.processed_request_keys[-MAX_REQUEST_KEYS:]

    def format_prompt_with_context(self, current_text: str) -> str:
        """Include recent conversation turns so the cloud agent has continuity."""
        if not self.history:
            return current_text
        lines = ["[Conversation Context]"]
        for item in self.history[-6:]:
            label = "User" if item["role"] == "user" else "Assistant"
            lines.append(f"{label}: {item['text']}")
        lines.append("")
        lines.append("[Current Message]")
        lines.append(current_text)
        return "\n".join(lines)


class ACPSessionStore:
    """Disk-persisted ACP session store with atomic writes."""

    def __init__(self, path: str | Path | None = None, retention_days: int = 0) -> None:
        self._path = Path(path) if path else None
        self._retention_sec = retention_days * 86400
        self.sessions: dict[str, ACPSession] = {}
        self._load()
        self._saved = {k: asdict(v) for k, v in self.sessions.items()}

    def _load(self) -> None:
        if not self._path or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Failed to load ACP sessions from %s: %s", self._path, exc)
            return
        for item in raw.get("sessions", []):
            sid = str(item.get("session_id", ""))
            if not sid:
                continue
            self.sessions[sid] = ACPSession(
                session_id=sid,
                target_agent=str(item.get("target_agent", "dots")),
                cwd=str(item.get("cwd", "")),
                closed=bool(item.get("closed", False)),
                history=[
                    {"role": str(h["role"]), "text": str(h["text"])}
                    for h in item.get("history", [])
                    if isinstance(h, dict) and "role" in h and "text" in h
                ],
                processed_request_keys=[
                    str(k) for k in item.get("processed_request_keys", [])
                ],
                active_task_id=item.get("active_task_id"),
                updated_at=float(item.get("updated_at") or time.time()),
            )

    def save(self) -> None:
        """Persist sessions atomically to disk."""
        if not self._path:
            return
        now = time.time()
        cutoff = now - self._retention_sec if self._retention_sec else 0.0
        for session in self.sessions.values():
            if session.updated_at < cutoff:
                session.history = []
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Multiple ACP processes may share the Linux VPS session store.
            with self._path.with_suffix(".lock").open("a") as lock:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX)
                disk = {}
                if self._path.exists():
                    data = json.loads(self._path.read_text(encoding="utf-8"))
                    disk = {row["session_id"]: row for row in data["sessions"]}
                current = {k: asdict(v) for k, v in self.sessions.items()}
                for sid, row in current.items():
                    if self._saved.get(sid) != row:
                        disk[sid] = row
                # Forget old messages but keep the session, so its chat can still be resumed.
                for row in disk.values():
                    # Files written before this field existed start counting now.
                    if row.setdefault("updated_at", now) < cutoff:
                        row["history"] = []
                payload = {"sessions": list(disk.values())}
                tmp = self._path.with_suffix(f".{uuid4().hex}.tmp")
                with tmp.open("x", encoding="utf-8") as out:
                    if os.name != "nt":
                        os.fchmod(out.fileno(), 0o600)
                    json.dump(payload, out, indent=2)
                tmp.replace(self._path)
                self._saved = current
        except Exception as exc:
            logger.warning("Failed to save ACP sessions to %s: %s", self._path, exc)

    def create(self, target_agent: str, cwd: str = "") -> ACPSession:
        """Create and persist a new ACP session."""
        session_id = f"acp_{uuid4().hex[:16]}"
        session = ACPSession(session_id=session_id, target_agent=target_agent, cwd=cwd)
        self.sessions[session_id] = session
        self.save()
        return session

    def get(self, session_id: str) -> ACPSession | None:
        return self.sessions.get(session_id)

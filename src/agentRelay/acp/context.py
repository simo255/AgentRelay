"""Presentation labels are never used to authorize a tool or select a destination."""

from __future__ import annotations

import hashlib
import re

from agentRelay.acp.sessions import ACPSession


def label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[\[\]\x00-\x1f]", " ", value).replace("\u2014", "-")
    return " ".join(text.split())[:64]


def group_label(session: ACPSession, app: str, thread: str, name: str = "") -> str:
    key = hashlib.sha256(f"{app}:{session.target_agent}:{thread}".encode()).hexdigest()
    if session.group_key != key:
        session.group_key = key
        session.group_name = ""
    session.group_name = label(name) or label(session.group_name) or f"Group {key[:8]}"
    return session.group_name


def reset_group(session: ACPSession) -> None:
    if session.group_key:
        session.group_key = session.group_name = ""


def recent(rows: list[dict]) -> list[dict]:
    """Bound the optional read to six short excerpts, oldest first."""
    return [{"speaker": label(row["speaker"]), "text": row["text"][:800]} for row in rows[-6:]]

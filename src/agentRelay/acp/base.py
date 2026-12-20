"""What the ACP gateway needs from a chat app. The gateway itself knows no app by name."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from agentRelay.acp.sessions import ACPSession


@dataclass(frozen=True)
class Access:
    """What a session may use to find the local tools of its app."""

    target: str
    # Dedicated OpenMausBot bot and socket. Empty when this session must not use them.
    bot_id: str = ""
    socket_path: str = ""


@dataclass(frozen=True)
class Turn:
    """One message being answered, for which the agent may contact the other bots of the app."""

    base_url: str
    token: str = field(repr=False)
    session: ACPSession
    task_id: str
    timeout: float
    # Tools bound to the session now. None after a cancel.
    current: Callable[[], object]
    prompt: str = field(default="", repr=False)


class ChatTools(Protocol):
    """The bots of one app, reachable during a turn."""

    # How long a turn may wait for the channel before it starts without these tools.
    attach_timeout: float

    async def attach(self, turn: Turn) -> asyncio.Task: ...


class ChatAppAdapter:
    """How one app writes its messages and offers its bots. Override only what the app needs."""

    id: str

    def local_reply(self, prompt: str) -> str | None:
        """Answer a recognized internal app request without opening a cloud task."""
        return None

    def group_prompt(
        self, prompt: str, session: ACPSession, tools: ChatTools | None
    ) -> str | None:
        """Return a compact group message, or None when this adapter does not apply."""
        return None

    def is_context(self, text: str) -> bool:
        """True for a text block the app wrote for its own agents, which must not be relayed."""
        return False

    def strip(self, text: str) -> str:
        """Remove what the app adds around the message. Unknown text must come back unchanged."""
        return text

    def connect(self, servers: list, access: Access) -> ChatTools | None:
        """Find the local tools of the app in the MCP servers it gives to a session."""
        return None

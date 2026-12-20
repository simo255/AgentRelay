"""The chat apps the gateway supports. Add the adapter of a new app to ADAPTERS."""

from __future__ import annotations

from typing import Any

from agentRelay.acp.base import Access, ChatAppAdapter, ChatTools
from agentRelay.acp.native import MausBotApp
from agentRelay.acp.openbot import OpenBotApp

# All adapters are tried in this order, because older versions of the apps do not give their name.
ADAPTERS: tuple[ChatAppAdapter, ...] = (OpenBotApp(), MausBotApp())


def message_text(prompt: Any) -> str:
    """Keep only the message: cloud agents have their own memory and must not read other chats."""
    if isinstance(prompt, list):
        texts = [b.get("text") for b in prompt if isinstance(b, dict) and b.get("type") == "text"]
        prompt = "\n\n".join(
            text.strip() for text in texts
            if isinstance(text, str) and text.strip()
            and not any(app.is_context(text) for app in ADAPTERS)
        )
    if not isinstance(prompt, str):
        return ""
    text = prompt.replace("\r\n", "\n").strip()
    for app in ADAPTERS:
        text = app.strip(text)
    return text.strip()


def connect_tools(servers: Any, access: Access) -> ChatTools | None:
    """Return the tools of the first app that recognizes its own server."""
    servers = servers if isinstance(servers, list) else []
    return next((tools for app in ADAPTERS if (tools := app.connect(servers, access))), None)

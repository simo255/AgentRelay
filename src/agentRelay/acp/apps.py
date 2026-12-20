"""The chat apps the gateway supports. Add the adapter of a new app to ADAPTERS."""

from __future__ import annotations

from typing import Any

from agentRelay.acp.base import Access, ChatAppAdapter, ChatTools
from agentRelay.acp.context import reset_group
from agentRelay.acp.native import MausBotApp
from agentRelay.acp.openbot import OpenBotApp
from agentRelay.acp.sessions import ACPSession

# All adapters are tried in this order, because older versions of the apps do not give their name.
ADAPTERS: tuple[ChatAppAdapter, ...] = (OpenBotApp(), MausBotApp())


def local_reply(app: str | None, prompt: str) -> str | None:
    return next((a.local_reply(prompt) for a in ADAPTERS if a.id == app), None)


def prompt_for_agent(text: str, session: ACPSession, native: ChatTools | None) -> str:
    """Keep the raw envelope local even when the app has no usable tool server."""
    for adapter in ADAPTERS:
        if (message := adapter.group_prompt(text, session, native)) is not None:
            return message
    reset_group(session)
    return text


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

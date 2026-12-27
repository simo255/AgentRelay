"""Every agent, defined once. To add one, add it here and give it a bridge in main.py.

The gateway imports this module too, so it must stay free of heavy libraries.
"""

from dataclasses import dataclass
from urllib.parse import urlparse


@dataclass(frozen=True)
class AgentSpec:
    id: str
    name: str
    # Names that models use for this agent, besides its ID.
    aliases: tuple[str, ...] = ()
    connection_mode: str = "mcp_pull"
    # How long a chat waits for its reply.
    chat_timeout_sec: int = 180
    # Silence after which the user is alerted.
    alert_after_sec: int = 600
    # Setting with the ID of its dedicated OpenMausBot bot, which may contact other bots.
    bot_id_setting: str = ""
    # Sites that its OAuth login returns to.
    login_hosts: tuple[str, ...] = ()


AGENTS: dict[str, AgentSpec] = {
    spec.id: spec
    for spec in (
        AgentSpec(
            "dots", "OpenAI Dots",
            aliases=("chatgpt", "openai", "openai_dots", "openai-dots", "gpt"),
            connection_mode="mcp_push",
            # Dots can start several minutes after being woken.
            chat_timeout_sec=900,
            bot_id_setting="DOTS_BOT_ID",
            login_hosts=("chatgpt.com", "openai.com"),
        ),
        AgentSpec(
            "duet", "Claude Duet",
            aliases=("claude", "anthropic", "claude_duet", "claude-duet"),
            login_hosts=("claude.ai", "anthropic.com"),
        ),
        AgentSpec(
            "gemini", "Gemini Agent",
            aliases=("google", "gemini_agent", "gemini-agent"),
            # One turn lasts up to 3 minutes, then the user has 10 to approve a message.
            chat_timeout_sec=900,
            bot_id_setting="GEMINI_BOT_ID",
            login_hosts=("googleusercontent.com", "google.com"),
        ),
        AgentSpec(
            "grok", "Grok",
            aliases=("xai", "x.ai", "x-ai", "grok_chat", "grok-chat"),
            bot_id_setting="GROK_BOT_ID",
            login_hosts=("grok.com", "x.ai"),
        ),
        AgentSpec(
            "muse", "Meta Muse",
            aliases=("meta", "meta_muse", "meta-muse"),
            # Muse sleeps between checks, which can be 20 minutes apart.
            chat_timeout_sec=1800,
            alert_after_sec=1500,
            bot_id_setting="MUSE_BOT_ID",
            login_hosts=("meta.ai", "meta.com"),
        ),
        AgentSpec(
            "mausbot", "OpenMausBot",
            aliases=("openmausbot", "open-mausbot", "maus"),
            connection_mode="local_hub",
        ),
    )
}

# Reason of a message stopped by the user after Gemini received it. The gateway shows it too.
GEMINI_NOT_STOPPED = (
    "Stopped here, but AgentRelay cannot stop Gemini: it may still finish this request. "
    "Check AgentRelay's discussion in the Gemini phone app."
)

# Reasoning effort choices exposed via ACP `thought_level` for Gemini.
# Wire values must match OpenBot's AGENT_REASONING_EFFORTS so the UI displays them.
GEMINI_DEFAULT_EFFORT = "low"
GEMINI_EFFORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("low", "Default"),
    ("medium", "4 Neon (Pro)"),
    ("high", "4 Carbon (Ultra)"),
    ("ultra", "4 Carbon · Deep Think"),
)
GEMINI_EFFORT_VALUES: tuple[str, ...] = tuple(v for v, _ in GEMINI_EFFORT_OPTIONS)
GEMINI_EFFORT_LABELS: dict[str, str] = dict(GEMINI_EFFORT_OPTIONS)
_GEMINI_EFFORT_ALIASES: dict[str, str] = {
    "default": "low",
    "neon": "medium",
    "carbon": "high",
    "carbon-high": "ultra",
    "max": "ultra",
    "xhigh": "ultra",
}


def normalize_gemini_effort(raw: str | None) -> str | None:
    """Return a canonical Gemini reasoning effort wire value, or None if invalid."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().lower()
    if cleaned in GEMINI_EFFORT_VALUES:
        return cleaned
    return _GEMINI_EFFORT_ALIASES.get(cleaned)

# Agents that a chat can talk to. OpenMausBot is where the chats are.
CHAT_AGENTS = tuple(key for key in AGENTS if key != "mausbot")
BOT_ID_SETTINGS = {s.id: s.bot_id_setting for s in AGENTS.values() if s.bot_id_setting}
_NAMES = {name: s.id for s in AGENTS.values() for name in (s.id, *s.aliases)}


def normalize_agent(name: str) -> str:
    """Return the ID of an agent from any of its names."""
    if agent_id := _NAMES.get(name.strip().lower()):
        return agent_id
    raise ValueError(f"Unknown agent_id '{name}'. Must be one of: {sorted(AGENTS)}")


def agent_from_login_url(url: str) -> str | None:
    """Suggest an identity for known clients. An unknown client must be chosen by the admin."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return None
    return next(
        (
            s.id
            for s in AGENTS.values()
            if any(hostname == h or hostname.endswith(f".{h}") for h in s.login_hosts)
        ),
        None,
    )

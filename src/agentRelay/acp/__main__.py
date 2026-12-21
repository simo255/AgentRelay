"""CLI entrypoint for `agentRelay-acp` (OpenMausBot customAcp driver)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from agentRelay import __version__
from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore
from agentRelay.acp.wrappers import install_wrappers
from agentRelay.core.agents import AGENTS, BOT_ID_SETTINGS, CHAT_AGENTS

WINDOWS = os.name == "nt"


def _load_env_file(path: str) -> dict[str, str]:
    values: dict[str, str] = {}
    env_path = Path(path)
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", maxsplit=1)
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentRelay-acp",
        description="Universal ACP Gateway (stdin/stdout JSON-RPC) for AgentRelay",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"agentRelay-acp {__version__}",
    )
    parser.add_argument(
        "--env-file",
        default=os.environ.get("ACP_ENV_FILE", ""),
        help="Optional .env file to load HUB_API_TOKEN and HUB_BASE_URL from",
    )
    parser.add_argument(
        "--target",
        default=os.environ.get("ACP_DEFAULT_TARGET", "dots"),
        choices=list(CHAT_AGENTS),
        help="Default target cloud agent ('dots', 'duet', 'gemini', 'grok' or 'muse')",
    )
    parser.add_argument(
        "--only-target",
        action="store_true",
        help="Offer only --target as a model, for a provider dedicated to one agent",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="AgentRelay server base URL (default: http://127.0.0.1:8200)",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="AgentRelay Bearer token (defaults to HUB_API_TOKEN env var or --env-file)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        help="Max seconds to wait (ACP_TIMEOUT_SEC, else "
        + ", ".join(f"{key} {AGENTS[key].chat_timeout_sec}" for key in CHAT_AGENTS) + ")",
    )
    parser.add_argument(
        "--sessions-path",
        default=os.environ.get("ACP_SESSIONS_PATH", "./data/acp_sessions.json"),
        help="Path to persistent ACP session JSON store",
    )
    parser.add_argument(
        "--install-wrappers",
        metavar="FOLDER",
        help="Create one command per agent in FOLDER, such as agentrelay-gemini, then exit. "
        "They keep --base-url, --env-file and --timeout, and store their sessions in the folder "
        "of --sessions-path. Existing files are not replaced. Linux and Mac only",
    )
    return parser


def resolve_runtime_options(argv: list[str] | None = None) -> tuple[argparse.Namespace, str, str]:
    args = build_parser().parse_args(argv)
    file_env = _load_env_file(args.env_file) if args.env_file else {}
    if args.timeout is None:
        args.timeout = float(
            os.environ.get("ACP_TIMEOUT_SEC") or file_env.get("ACP_TIMEOUT_SEC")
            or AGENTS[args.target].chat_timeout_sec
        )
    base_url = (
        args.base_url
        or os.environ.get("HUB_BASE_URL")
        or file_env.get("HUB_BASE_URL")
        or "http://127.0.0.1:8200"
    )
    token = args.token or os.environ.get("HUB_API_TOKEN") or file_env.get("HUB_API_TOKEN") or ""
    return args, base_url, token


def _install_wrappers(argv: list[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if WINDOWS:
        parser.error("--install-wrappers is for Linux and Mac. On Windows, use the full path of "
                     "agentRelay-acp with --target")
    if args.token:
        parser.error("a token is not written in a wrapper. Put HUB_API_TOKEN in a private file "
                     "and use --env-file, or set it as an environment variable of the agent")
    if args.env_file and not Path(args.env_file).expanduser().is_file():
        parser.error(f"--env-file not found: {args.env_file}")
    created, kept = install_wrappers(
        args.install_wrappers, Path(args.sessions_path).parent, args.base_url or "",
        args.env_file, args.timeout,
    )
    for path in created:
        print(f"Created {path}")
    for path in kept:
        print(f"Kept    {path} (already there, not changed)")
    return 0


def main(argv: list[str] | None = None) -> int:
    if build_parser().parse_args(argv).install_wrappers:
        return _install_wrappers(argv)
    # Keep stdout strictly reserved for ACP JSON-RPC NDJSON frames
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args, base_url, token = resolve_runtime_options(argv)
    env = _load_env_file(args.env_file) if args.env_file else {}
    retention_days = int(os.environ.get("RETENTION_DAYS") or env.get("RETENTION_DAYS") or 90)
    store = ACPSessionStore(path=args.sessions_path, retention_days=retention_days)
    bot_setting = BOT_ID_SETTINGS.get(args.target, "")
    bot_id = os.getenv(bot_setting, env.get(bot_setting, "")) if bot_setting else ""
    socket_path = os.getenv("RELAY_SOCKET", env.get("RELAY_SOCKET", ""))
    gateway = ACPGateway(
        bot_id=bot_id,
        socket_path=socket_path,
        base_url=base_url,
        token=token,
        default_target=args.target,
        timeout_sec=args.timeout,
        session_store=store,
        only_target=args.only_target,
    )
    try:
        asyncio.run(gateway.run_stdio())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

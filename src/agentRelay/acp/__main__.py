"""CLI entrypoint for `agentRelay-acp` (OpenMausBot customAcp driver)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.roster import BOT_ID_SETTINGS
from agentRelay.acp.sessions import VALID_TARGETS, ACPSessionStore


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
        version="agentRelay-acp 0.1.0",
    )
    parser.add_argument(
        "--env-file",
        default=os.environ.get("ACP_ENV_FILE", ""),
        help="Optional .env file to load HUB_API_TOKEN and HUB_BASE_URL from",
    )
    parser.add_argument(
        "--target",
        default=os.environ.get("ACP_DEFAULT_TARGET", "dots"),
        choices=list(VALID_TARGETS),
        help="Default target cloud agent ('dots', 'duet', 'gemini' or 'muse')",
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
        help="Max seconds to wait (ACP_TIMEOUT_SEC, else dots 900, muse 1800, others 180)",
    )
    parser.add_argument(
        "--sessions-path",
        default=os.environ.get("ACP_SESSIONS_PATH", "./data/acp_sessions.json"),
        help="Path to persistent ACP session JSON store",
    )
    return parser


def resolve_runtime_options(argv: list[str] | None = None) -> tuple[argparse.Namespace, str, str]:
    args = build_parser().parse_args(argv)
    file_env = _load_env_file(args.env_file) if args.env_file else {}
    if args.timeout is None:
        # Dots can start several minutes after being woken. Muse sleeps between scheduled checks.
        default_timeout = {"dots": 900, "muse": 1800}.get(args.target, 180)
        args.timeout = float(
            os.environ.get("ACP_TIMEOUT_SEC") or file_env.get("ACP_TIMEOUT_SEC") or default_timeout
        )
    base_url = (
        args.base_url
        or os.environ.get("HUB_BASE_URL")
        or file_env.get("HUB_BASE_URL")
        or "http://127.0.0.1:8200"
    )
    token = args.token or os.environ.get("HUB_API_TOKEN") or file_env.get("HUB_API_TOKEN") or ""
    return args, base_url, token


def main(argv: list[str] | None = None) -> int:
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
    gateway = ACPGateway(
        bot_id=os.getenv(bot_setting, env.get(bot_setting, "")) if bot_setting else "",
        socket_path=os.getenv("ZOUDOT_SOCKET", env.get("ZOUDOT_SOCKET", "")),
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

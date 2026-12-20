"""Short commands such as `agentrelay-gemini`, one per agent, for apps that want a single path."""

from __future__ import annotations

import shlex
import sys
from pathlib import Path

from agentRelay.core.agents import CHAT_AGENTS


def wrapper_text(
    agent: str, sessions_dir: Path, base_url: str = "", env_file: str = "",
    timeout: float | None = None,
) -> str:
    # The path of Python is not resolved: in a virtualenv it is a link, and the link matters.
    command = [
        str(Path(sys.executable).absolute()), "-P", "-m", "agentRelay.acp",
        "--target", agent, "--only-target",
        "--sessions-path", str(sessions_dir / f"acp_{agent}.json"),
    ]
    if base_url:
        command += ["--base-url", base_url]
    if env_file:
        command += ["--env-file", str(Path(env_file).expanduser().resolve())]
    if timeout is not None:
        command += ["--timeout", str(timeout)]
    return f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n'


def install_wrappers(
    folder: str, sessions_dir: Path, base_url: str = "", env_file: str = "",
    timeout: float | None = None,
) -> tuple[list[Path], list[Path]]:
    """Create the missing wrappers. Return those created and those already there, left as is."""
    target = Path(folder).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    created, kept = [], []
    for agent in CHAT_AGENTS:
        path = target / f"agentrelay-{agent}"
        text = wrapper_text(
            agent, sessions_dir.expanduser().resolve(), base_url, env_file, timeout
        )
        try:
            with path.open("x", encoding="utf-8", newline="\n") as file:
                file.write(text)
        except FileExistsError:
            kept.append(path)
            continue
        path.chmod(0o755)
        created.append(path)
    return created, kept

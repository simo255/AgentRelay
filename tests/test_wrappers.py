"""`agentRelay-acp --install-wrappers` creates one short command per agent."""

import os
import shlex
import subprocess

import pytest

from agentRelay import __version__
from agentRelay.acp import __main__ as cli
from agentRelay.acp.wrappers import install_wrappers
from agentRelay.core.agents import CHAT_AGENTS


def _arguments(path):
    line = path.read_text(encoding="utf-8").splitlines()[1]
    words = shlex.split(line)
    assert words[0] == "exec" and words[-1] == "$@"
    return words[words.index("agentRelay.acp") + 1:-1]


def test_each_agent_gets_its_own_command(tmp_path) -> None:
    env = tmp_path / "my relay.env"
    env.write_text("HUB_API_TOKEN=secret-from-file\n", encoding="utf-8")
    created, kept = install_wrappers(
        str(tmp_path / "bin"), tmp_path / "data", "https://relay.example.com", str(env)
    )
    assert [p.name for p in created] == [f"agentrelay-{a}" for a in CHAT_AGENTS]
    assert kept == []
    sessions = set()
    for agent, path in zip(CHAT_AGENTS, created, strict=True):
        args, base_url, token = cli.resolve_runtime_options(_arguments(path))
        assert (args.target, args.only_target) == (agent, True)
        assert base_url == "https://relay.example.com"
        assert args.env_file == str(env.resolve())
        assert "secret-from-file" not in path.read_text(encoding="utf-8")
        sessions.add(args.sessions_path)
    assert len(sessions) == len(CHAT_AGENTS)


def test_existing_command_is_never_replaced(tmp_path) -> None:
    mine = tmp_path / "agentrelay-dots"
    mine.write_text("my own script", encoding="utf-8")
    created, kept = install_wrappers(str(tmp_path), tmp_path)
    assert kept == [mine.resolve()]
    assert mine.read_text(encoding="utf-8") == "my own script"
    assert len(created) == len(CHAT_AGENTS) - 1


@pytest.mark.parametrize("extra", [["--token", "secret"], ["--env-file", "missing.env"]])
def test_refused_options_create_nothing(tmp_path, monkeypatch, extra) -> None:
    monkeypatch.setattr(cli, "WINDOWS", False)
    folder = tmp_path / "bin"
    with pytest.raises(SystemExit):
        cli.main(["--install-wrappers", str(folder), *extra])
    assert not folder.exists()


def test_windows_is_told_to_use_the_command_directly(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "WINDOWS", True)
    with pytest.raises(SystemExit):
        cli.main(["--install-wrappers", str(tmp_path / "bin")])
    assert "Linux and Mac" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="shell scripts")
def test_command_runs(tmp_path) -> None:
    assert cli.main(["--install-wrappers", str(tmp_path / "bin"),
                     "--sessions-path", str(tmp_path / "data" / "x.json")]) == 0
    result = subprocess.run(
        [str(tmp_path / "bin" / "agentrelay-gemini"), "--version"],
        capture_output=True, text=True, check=True, cwd=tmp_path,
    )
    assert __version__ in result.stdout

# Contributing

Thanks for helping. Small, focused pull requests are the easiest to review. For a large change, open an issue first.

## Set up

```bash
python -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

## Before you open a pull request

```bash
pytest
ruff check src tests
```

On Linux, also run the full round trip if you changed `acp/` or `mcp_server/`:

```bash
PYTHONPATH=src python tests/phase1_smoke.py
```

Add a test for each behavior you change. AgentRelay runs no AI model, so tests need no API key.

## Good to know

- Read section 4 of [AGENTS.md](AGENTS.md) before changing MCP or OAuth code. Each item fixes a real failure.
- To add a chat app or an agent, see [docs/add-an-app.md](docs/add-an-app.md).
- Prompts live in `src/agentRelay/ui/setup_guide.py`, and problems in `src/agentRelay/ui/problems.py`. After a change, run `python docs/generate.py` to update the docs.
- The dashboard has no build step. Its HTML, CSS and JavaScript are in `src/agentRelay/ui/templates`.
- Never commit a real token, webhook address, domain, bot ID or message. Use `relay.example.com` in examples.

By contributing, you agree that your work is released under the [MIT License](LICENSE).

[AgentRelay](README.md) / Contributing

# Contribute to AgentRelay

Small pull requests with a clear example are easiest to review. For a large change, open an issue first.
For vulnerabilities, use [private reporting](SECURITY.md#report-a-vulnerability).

## Prepare a checkout

Use Python 3.12+ in a clean checkout with no production `.env`, active webhooks or account sessions.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

On Windows PowerShell, activate with `.\.venv\Scripts\Activate.ps1` instead of `source`.
Tests simulate agents locally and require no paid account.

## Choose a starting point

- [Trace one request](SPEC.md#trace-one-request) to see how the gateway, server and connector fit together.
- [Register a chat app or agent](docs/add-an-app.md) and add tests for its behavior.
- Check [known deployment pitfalls](AGENTS.md) before changing OAuth, subscriptions or MCP routing.

## Update documentation

Edit the [README](README.md) for the first-time experience and [the docs index](docs/README.md) for navigation.
Use sample data and `relay.example.com`. Never include real messages, bot IDs, tokens, webhook URLs or sessions in screenshots or fixtures.

| To change | Edit |
| --- | --- |
| Setup steps and prompts | [setup_guide.py](src/agentRelay/ui/setup_guide.py) |
| Status explanations and fixes | [problems.py](src/agentRelay/ui/problems.py) |
| Shared guides' layout and navigation | [generate.py](docs/generate.py) |
| Dashboard HTML, CSS, JavaScript or SVG | [UI templates](src/agentRelay/ui/templates/) |

Run `python docs/generate.py` and include the generated `docs/setup.md` and `docs/troubleshooting.md` with any source changes.
Check links, screenshots and diagram labels in the rendered pages. The dashboard needs no frontend build.

## Check your change

```bash
ruff check src tests docs scripts integrations
python -m pytest -q tests integrations/gemini/test_session.py integrations/gemini/test_direct.py
python scripts/verify_install.py --smoke
```

On Linux, also run `PYTHONPATH=src python tests/phase1_smoke.py` after ACP or MCP changes.
In your pull request, describe the user-visible change and which checks you ran.
Distinguish simulated tasks from any live provider checks.

Contributions are released under the [MIT License](LICENSE).

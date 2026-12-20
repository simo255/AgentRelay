"""AgentRelay — Open Source Multi-Agent MCP Orchestrator."""

from importlib.metadata import PackageNotFoundError, version

try:
    # A deployed copy ends with the commit it was built from, such as 0.1.0+g1a2b3c4.
    __version__ = version("agentRelay")
except PackageNotFoundError:
    __version__ = "0+unknown"

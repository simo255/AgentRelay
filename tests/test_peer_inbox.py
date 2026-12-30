from itertools import permutations

import pytest

from agentRelay.auth import AuthenticatedPrincipal, current_principal
from agentRelay.core.agents import AGENTS


@pytest.mark.parametrize("sender,recipient", permutations(AGENTS, 2))
async def test_peer_inbox_roundtrip(app_instance, sender, recipient):
    tools = app_instance.state.mcp_bundle
    token = current_principal.set(AuthenticatedPrincipal(sender))
    try:
        receipt = await tools.task_assign(sender, recipient, "Question", "Hello", False)
        current_principal.set(AuthenticatedPrincipal(recipient))
        inbox = await tools.task_list(recipient)
        assert inbox[0]["task"]["id"] == receipt["task_id"]
        assert "mausbot" not in inbox[0]
        await tools.task_submit(receipt["task_id"], recipient, "Received")
        current_principal.set(AuthenticatedPrincipal(sender))
        sent = await tools.task_list(sender, "sent")
        assert sent[0]["task"]["id"] == receipt["task_id"]
        assert sent[0]["task"]["result"] == "Received"
    finally:
        current_principal.reset(token)

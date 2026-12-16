"""OpenMausBot adds passages of other chats to a message. Cloud agents must not receive them."""

import pytest

from agentRelay.acp.gateway import _extract_prompt_text

TIME = "Current time when this message was sent: Tuesday, 2000-01-04 12:41 UTC.\n\n"
RECALL = (
    "Recalled for this message — passages from your own memory files and earlier conversations. "
    "They are your own notes.\n\n[1] room \"Other chat\": User: private words\n"
    "[2] notes.md: more private words…\n[end of recalled passages — the message follows]\n\n"
)
PREAMBLE = "You are a test assistant in OpenMausBot.\nRules...\n"


@pytest.mark.parametrize("before", ["", TIME, RECALL, TIME + RECALL, PREAMBLE + TIME + RECALL])
@pytest.mark.parametrize("message", [
    "Compare trois casques",
    "First line\n\nSecond line",
    "What does [end of recalled passages — the message follows] mean?",
    "[You are joining this conversation mid-thread. The conversation so far:]\n\nUser: Hi",
])
def test_only_the_message_is_kept(before, message):
    assert _extract_prompt_text(before + message) == message
    assert _extract_prompt_text([{"type": "text", "text": before + message}]) == message


@pytest.mark.parametrize("message", [
    "[From @Meta (bot) · assignment 1 for the user]\nthe user asked: \"beach?\"",
    "user: @Meta beach or mountain?\nMeta: I asked.\n\n(Reply to the conversation)",
    "Recalled for this message without any end marker",
    "Explain this: " + RECALL + "Thanks",
])
def test_other_messages_are_untouched(message):
    assert _extract_prompt_text(message) == message


async def test_waiting_chats_ask_for_progress(app_instance):
    router, bundle = app_instance.state.router, app_instance.state.mcp_bundle
    for notify_origin in (False, True):
        await router.assign_task("mausbot", "muse", str(notify_origin), "i", wake_target=False,
                                 notify_origin=notify_origin)
    items = {i["task"]["title"]: i for i in await bundle.task_list(agent_id="muse")}
    assert "task_progress" in items["False"]["progress_required"]
    assert "progress_required" not in items["True"]

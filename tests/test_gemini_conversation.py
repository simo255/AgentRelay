"""Messages to Gemini Agent stay in AgentRelay's own discussion, never the user's main one."""

import json
from types import SimpleNamespace

import httpx
import pytest

from agentRelay.bridges import gemini_session
from agentRelay.bridges.gemini_bridge import GeminiDirect, task_prompt
from agentRelay.bridges.gemini_session import delete_thread, save, thread_path, threads_path
from agentRelay.bridges.gemini_transport import Rejected, Session

COOKIES = [
    {"name": name, "value": "x", "domain": ".google.com"}
    for name in ("__Secure-1PSID", "__Secure-3PSID")
]
PAGE = '<script>window.WIZ_global_data = {"SNlM0e":"token","cfb2h":"bl"};</script>'


@pytest.fixture
def gemini(tmp_path, monkeypatch):
    """A fake Gemini that opens a discussion for a message without identifiers."""
    path = tmp_path / "session.json"
    save(path, Session("xsrf", "ctx", "sig"), COOKIES, {})
    # Files saved by older versions name the user's main discussion.
    path.write_text(json.dumps(json.loads(path.read_text()) | {"conversation": "c_main"}))
    state = SimpleNamespace(path=path, sent=[], chats={}, broken=False, pages=0)

    def answer(request):
        if request.url.path == "/agent":
            state.pages += 1
            return httpx.Response(200, text=PAGE)
        if request.method == "GET":
            return httpx.Response(200, text="xsrf-token")
        variables = json.loads(request.content)["variables"]
        sent = variables["input"]["request"]
        state.sent.append((variables, sent))
        if state.broken:
            return httpx.Response(200, text="{")
        ids, number = sent["identifiers"], len(state.sent)
        chat = ids.get("conversationId") or f"c_{number}"
        last = state.chats.get(chat)
        assert ids == ({} if last is None else {
            "conversationId": chat, "parentRequestId": last[0], "parentResponseId": last[1]})
        state.chats[chat] = f"r_{number}", f"rc_{number}"
        return httpx.Response(200, json={"data": {"generate": {
            "phase": "COMPLETED", "conversationId": chat, "turn": {
                "currentTurnIdentifiers": {"conversationId": chat, "requestId": f"r_{number}"},
                "response": {"selectedResponseId": f"rc_{number}", "modelResponses": [
                    {"responseId": f"rc_{number}", "textResponse": {"text": "OK"}}]}}}}})

    real = httpx.Client
    monkeypatch.setattr(gemini_session.httpx, "Client", lambda **options: real(
        transport=httpx.MockTransport(answer), **options))
    return state


def test_every_message_continues_the_same_separate_discussion(gemini):
    # A new GeminiDirect each time, as after a restart.
    assert [GeminiDirect(None, str(gemini.path))._deliver("Hi") for _ in range(3)] == ["OK"] * 3
    assert gemini.chats == {"c_1": ("r_3", "rc_3")}
    for variables, request in gemini.sent:
        assert request["isAgentChat"] is True
        assert request["userSelectedFeatureMode"] == "FEATURE_MODE_REMY"
        assert "isAgentDirectMessage" not in request
        assert variables["isAgentDirectMessage"] is False


def test_a_message_loads_the_agent_page_once(gemini):
    GeminiDirect(None, str(gemini.path))._deliver("Hi")
    assert (gemini.pages, len(gemini.sent)) == (1, 1)


def test_a_new_sign_in_keeps_the_discussion(gemini):
    GeminiDirect(None, str(gemini.path))._deliver("Hi")
    save(gemini.path, Session("new", "ctx", "sig"), COOKIES, {})
    GeminiDirect(None, str(gemini.path))._deliver("Hi")
    assert list(gemini.chats) == ["c_1"]


def test_an_unreadable_reply_keeps_the_last_known_message(gemini):
    direct = GeminiDirect(None, str(gemini.path))
    direct._deliver("Hi")
    gemini.broken = True
    with pytest.raises(Rejected):
        direct._deliver("Hi")
    gemini.broken = False
    direct._deliver("Hi")
    assert gemini.chats == {"c_1": ("r_3", "rc_3")}


@pytest.mark.parametrize("saved", ["{", "{}", '{"conversation":"c","request":"","response":"r"}'])
def test_nothing_is_sent_when_the_saved_discussion_is_unreadable(gemini, saved):
    thread_path(gemini.path).write_text(saved)
    with pytest.raises(Rejected, match="discussion unreadable"):
        GeminiDirect(None, str(gemini.path))._deliver("Hi")
    assert not gemini.sent


def test_the_message_comes_first_with_at_most_one_added_line():
    def prompt(text, turn=None, sender="mausbot"):
        return task_prompt(SimpleNamespace(id="t1", from_agent=sender, instructions=text), turn)

    assert prompt("Hello") == "Hello"
    assert prompt("Hello", "u1") == (
        "Hello\n\n(AgentRelay: answer here. Only to contact another bot: task_id=t1, turn_id=u1)")
    for text, sender in (("Question from OpenBot teammate Zed:\nHi", "mausbot"), ("Hi", "dots")):
        sent = prompt(text, "u1", sender)
        assert sent.startswith(text) and "cannot approve sensitive actions" in sent
        assert len(sent.removeprefix(text).strip().splitlines()) == 1


def test_isolated_thread_keys_keep_separate_discussions(gemini):
    direct = GeminiDirect(None, str(gemini.path))
    direct._deliver("First in A", thread_key="acp:s1")
    direct._deliver("First in B", thread_key="acp:s2")
    direct._deliver("Second in A", thread_key="acp:s1")
    direct._deliver("Default", thread_key=None)
    assert gemini.chats == {
        "c_1": ("r_3", "rc_3"),
        "c_2": ("r_2", "rc_2"),
        "c_4": ("r_4", "rc_4"),
    }


def test_a_new_sign_in_keeps_all_isolated_threads(gemini):
    GeminiDirect(None, str(gemini.path))._deliver("Hi A", thread_key="acp:s1")
    GeminiDirect(None, str(gemini.path))._deliver("Hi B", thread_key="acp:s2")
    save(gemini.path, Session("new", "ctx", "sig"), COOKIES, {})
    GeminiDirect(None, str(gemini.path))._deliver("Again A", thread_key="acp:s1")
    GeminiDirect(None, str(gemini.path))._deliver("Again B", thread_key="acp:s2")
    assert sorted(gemini.chats) == ["c_1", "c_2"]


@pytest.mark.parametrize(
    "saved",
    [
        "{",
        "[]",
        '{"acp:s1": "bad"}',
        '{"acp:s1": {"conversation":"c","request":"","response":"r"}}',
    ],
)
def test_nothing_is_sent_when_isolated_threads_file_is_unreadable(gemini, saved):
    threads_path(gemini.path).write_text(saved)
    with pytest.raises(Rejected, match="discussion unreadable"):
        GeminiDirect(None, str(gemini.path))._deliver("Hi", thread_key="acp:s1")
    assert not gemini.sent


def test_delete_thread_resets_only_that_key(gemini):
    direct = GeminiDirect(None, str(gemini.path))
    direct._deliver("Hi A", thread_key="acp:s1")
    direct._deliver("Hi B", thread_key="acp:s2")
    assert delete_thread(gemini.path, "acp:s1") is True
    assert delete_thread(gemini.path, "acp:s1") is False
    direct._deliver("Fresh A", thread_key="acp:s1")
    direct._deliver("Continue B", thread_key="acp:s2")
    assert gemini.chats == {
        "c_1": ("r_1", "rc_1"),
        "c_2": ("r_4", "rc_4"),
        "c_3": ("r_3", "rc_3"),
    }

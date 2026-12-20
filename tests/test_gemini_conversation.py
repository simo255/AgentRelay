"""Messages to Gemini must continue the one Agent discussion, never erase it."""

import json
from types import SimpleNamespace

import httpx
import pytest

from agentRelay.bridges import gemini_session
from agentRelay.bridges.gemini_bridge import GeminiDirect, task_prompt
from agentRelay.bridges.gemini_session import save
from agentRelay.bridges.gemini_transport import Rejected, Session

COOKIES = [
    {"name": name, "value": "x", "domain": ".google.com"}
    for name in ("__Secure-1PSID", "__Secure-3PSID")
]


def turn(number, response="rc_{}"):
    return {"node": {
        "currentTurnIdentifiers": {"conversationId": "c_1", "requestId": f"r_{number}"},
        "requestTimestampMicros": str(number),
        "response": {"selectedResponseId": response and response.format(number)}}}


def page(turns):
    """Google sends this data in pieces, as JSON text inside JSON."""
    text = json.dumps([{"data": {"viewer": {"monothreadConversationTurns": {"edges": turns}}}}])
    scripts = "".join(
        '<script type="application/json" data-bg3-relay-preload nonce="n">'
        + json.dumps({"events": [{"id": "thread:0", "kind": "chunk", "chunk": piece}]})
        + "</script>"
        for piece in (text[:40], text[40:])
    )
    scripts = '<script data-bg3-relay-preload>{"other":1}</script>' + scripts
    return '<script>window.WIZ_global_data = {"SNlM0e":"token","cfb2h":"bl"};</script>' + scripts


@pytest.fixture
def gemini(tmp_path, monkeypatch):
    """A fake Gemini that, like the real one, erases the discussion without parent IDs."""
    path = tmp_path / "session.json"
    save(path, Session("xsrf", "ctx", "sig", "c_old"), COOKIES, {})
    state = SimpleNamespace(turns=[], html=None, posts=0)

    def answer(request):
        if request.url.path == "/agent":
            return httpx.Response(200, text=state.html or page(state.turns))
        if request.method == "GET":
            return httpx.Response(200, text="xsrf-token")
        state.posts += 1
        ids = json.loads(request.content)["variables"]["input"]["request"]["identifiers"]
        last = max(state.turns, key=lambda t: int(t["node"]["requestTimestampMicros"]),
                   default=None)
        follows = last and ids == {
            "conversationId": "c_1",
            "parentRequestId": last["node"]["currentTurnIdentifiers"]["requestId"],
            "parentResponseId": last["node"]["response"]["selectedResponseId"]}
        state.turns = [turn(100 + state.posts), *(state.turns if follows else [])]
        reply = {"modelResponses": [{"responseId": "r", "textResponse": {"text": "OK"}}]}
        return httpx.Response(200, json={"data": {"generate": {
            "phase": "COMPLETED", "conversationId": "c_1", "turn": {"response": reply}}}})

    real = httpx.Client
    monkeypatch.setattr(gemini_session.httpx, "Client", lambda **options: real(
        transport=httpx.MockTransport(answer), **options))
    state.direct = GeminiDirect(None, str(path))
    return state


@pytest.mark.parametrize("before", [[], [turn(1), turn(2)], [turn(2), turn(1)]])
def test_messages_are_added_to_the_discussion(gemini, before):
    gemini.turns = before
    assert [gemini.direct._deliver("Hi") for _ in range(3)] == ["OK"] * 3
    assert len(gemini.turns) == len(before) + 3


@pytest.mark.parametrize("html", [
    page([]).split("</script>")[0], page([turn(1, response=None)]), page([{"node": {}}]),
])
def test_nothing_is_sent_when_the_last_message_is_unknown(gemini, html):
    gemini.html = html
    with pytest.raises(Rejected, match="discussion not found"):
        gemini.direct._deliver("Hi")
    assert gemini.posts == 0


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

"""Offline protocol tests. No browser, authentication or Google access."""
import json

import httpx
import pytest

from direct import AGENT, ENDPOINT, Rejected, Session, parse, probe, send


def test_signed_out_200_stops_before_post():
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, html=" " * 16360 +
                              '<a href="https://accounts.google.com/ServiceLogin">Sign in</a>')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Rejected, match="sign-in required"):
            send(client, Session("stale", "context", "signature"), "test")


def frame(text="OK", cid="agent-thread", **fields):
    return {"data": {"generate": {
        "phase": "COMPLETED", "conversationId": cid,
        "turn": {"response": {"selectedResponseId": "b", "modelResponses": [
            {"responseId": "a", "markdownResponse": "unrelated"},
            {"responseId": "b", "textResponse": {"text": text}},
        ]}}, **fields,
    }}}


def test_probe():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if request.method == "GET":
            return httpx.Response(200, html='window.WIZ_global_data = {"SNlM0e":"token"};')
        variables = json.loads(request.content)["variables"]
        req = variables["input"]["request"]
        # Use the relay's dedicated Agent discussion, never the user's main chat.
        assert variables["isAgentDirectMessage"] is False
        assert "isAgentDirectMessage" not in req
        assert req["isAgentChat"] and req["userSelectedFeatureMode"] == "FEATURE_MODE_REMY"
        assert req["clientTurnId"] == variables["input"]["clientTurnId"]
        marker = req["query"]["text"].split()[2]
        stream = [frame("intermediate", phase="RUNNING", finalResponse=True), frame(marker)]
        return httpx.Response(200, content=")]}'\n" + json.dumps(stream))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = probe(client, Session("csrf", "context", "signature"))
    assert result.text.startswith("AR-") and result.conversation == "agent-thread"
    assert calls == [AGENT, ENDPOINT]


@pytest.mark.parametrize("redirect", ["/app", "https://accounts.google.com", None])
def test_no_post_without_session_or_on_redirect(redirect):
    def handler(request):
        assert str(request.url) == AGENT and request.method == "GET"
        if redirect:
            return httpx.Response(302, headers={"location": redirect})
        return httpx.Response(200, html='window.WIZ_global_data = {"SNlM0e":"token"};')

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Rejected):
            send(client, Session("a","b","c") if redirect else None, "test")


@pytest.mark.parametrize("bad", [
    frame(cid="wrong"), frame(cid=""), frame(clientTurnId="wrong"),
    frame(isAgentChat=False), frame(isAgentDirectMessage=True),
    frame(phase="REQUIRES_CLIENT_ACTION"), frame(phase="RUNNING"),
    frame(phase="FAILED"), {"errors": ["error"]},
])
def test_reject_unconfirmed(bad):
    with pytest.raises(Rejected):
        parse(json.dumps(bad).encode(), "turn", "agent-thread")


def test_no_retry_after_send():
    posts = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, html='window.WIZ_global_data = {"SNlM0e":"token"};')
        posts.append(request.url)
        return httpx.Response(307, headers={"location": "/app"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(Rejected):
            send(client, Session("a","b","c"), "test")
    assert len(posts) == 1

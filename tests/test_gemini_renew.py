"""Offline tests for on-demand Gemini Chrome session renewal."""

from __future__ import annotations

import json
from contextlib import contextmanager

import httpx
import pytest

from agentRelay.bridges import gemini_bridge, gemini_browser, gemini_session
from agentRelay.bridges.gemini_transport import Candidate, Rejected, SignedOut

_COOKIES = [
    {"name": "__Secure-1PSID", "value": "main1", "domain": ".google.com", "path": "/"},
    {"name": "__Secure-3PSID", "value": "main3", "domain": ".google.com", "path": "/"},
]
_PAGE = 'window.WIZ_global_data = {"SNlM0e":"tok","cfb2h":"bl","TuX5cc":"en"};'


class _DummyProc:
    def poll(self):
        return 0

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


@pytest.fixture(autouse=True)
def _reset_refresh_cooldown():
    gemini_browser._last_refresh.clear()
    yield
    gemini_browser._last_refresh.clear()


def test_parse_devtools_port():
    line = "DevTools listening on ws://127.0.0.1:43215/devtools/browser/abc-123\n"
    assert gemini_browser.parse_devtools_port(line) == 43215
    assert gemini_browser.parse_devtools_port("nothing here") is None


def test_refresh_session_saves_and_keeps_thread(tmp_path, monkeypatch):
    session_path = tmp_path / "gemini_session.json"
    gemini_session.save_thread(session_path, "conv-1", "req-1", "resp-1")

    monkeypatch.setattr(gemini_browser, "_spawn_chrome", lambda *a, **kw: _DummyProc())
    monkeypatch.setattr(gemini_browser, "_wait_for_port", lambda *a, **kw: 9222)
    monkeypatch.setattr(
        gemini_browser, "_page_ws_url", lambda *a, **kw: "ws://127.0.0.1:9222/page/1"
    )
    monkeypatch.setattr(
        gemini_browser,
        "extract_via_cdp",
        lambda *a, **kw: ("https://gemini.google.com/agent", _PAGE, _COOKIES),
    )

    real_client = httpx.Client

    def fake_handler(request):
        assert request.url.path.endswith("/xsrfToken")
        return httpx.Response(200, text="fresh-xsrf")

    monkeypatch.setattr(
        gemini_browser.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(fake_handler)),
    )

    count = gemini_browser.refresh_session(tmp_path / "profile", session_path)
    assert count == 2
    saved, cookies, meta = gemini_session.load(session_path)
    assert saved.xsrf == "fresh-xsrf"
    assert meta["bl"] == "bl"
    assert {c["name"] for c in cookies} == {"__Secure-1PSID", "__Secure-3PSID"}
    assert gemini_session.load_thread(session_path) == ("conv-1", "req-1", "resp-1")


@pytest.mark.parametrize(
    "url,html",
    [
        ("https://accounts.google.com/v3/signin/identifier", _PAGE),
        ("https://gemini.google.com/agent", 'window.WIZ_global_data = {"cfb2h":"bl"};'),
    ],
)
def test_signed_out_leaves_existing_session_untouched(tmp_path, monkeypatch, url, html):
    session_path = tmp_path / "gemini_session.json"
    original = json.dumps({"existing": True})
    session_path.write_text(original, encoding="utf-8")

    monkeypatch.setattr(gemini_browser, "_spawn_chrome", lambda *a, **kw: _DummyProc())
    monkeypatch.setattr(gemini_browser, "_wait_for_port", lambda *a, **kw: 9222)
    monkeypatch.setattr(
        gemini_browser, "_page_ws_url", lambda *a, **kw: "ws://127.0.0.1:9222/page/1"
    )
    monkeypatch.setattr(gemini_browser, "extract_via_cdp", lambda *a, **kw: (url, html, _COOKIES))

    with pytest.raises(SignedOut):
        gemini_browser.refresh_session(tmp_path / "profile", session_path)
    assert session_path.read_text(encoding="utf-8") == original


def test_deliver_refreshes_once_on_signed_out(tmp_path, monkeypatch):
    session_path = tmp_path / "gemini_session.json"
    profile_path = tmp_path / "profile"
    direct = gemini_bridge.GeminiDirect(
        router=None,
        session_path=str(session_path),
        profile_path=str(profile_path),
        chrome_user="gemini",
    )

    opens = 0
    refreshes = []
    sends = 0

    @contextmanager
    def fake_open(_path):
        nonlocal opens
        opens += 1
        if opens == 1:
            raise SignedOut("Google sign-in required")
        yield object(), object()

    def fake_refresh(profile, session, user=None):
        refreshes.append((profile, session, user))
        return 2

    def fake_send(_client, _session, prompt, *, page_checked=False):
        nonlocal sends
        sends += 1
        assert prompt == "hi"
        assert page_checked is True
        return Candidate("conv-1", "req-1", "resp-1", "hello back", 0.5, "turn-1")

    monkeypatch.setattr(gemini_bridge, "open_session", fake_open)
    monkeypatch.setattr(gemini_bridge, "refresh_session", fake_refresh)
    monkeypatch.setattr(gemini_bridge, "send", fake_send)

    assert direct._deliver("hi") == "hello back"
    assert opens == 2
    assert sends == 1
    assert refreshes == [(profile_path, session_path, "gemini")]


def test_deliver_propagates_signed_out_when_refresh_fails(tmp_path, monkeypatch):
    direct = gemini_bridge.GeminiDirect(
        router=None,
        session_path=str(tmp_path / "gemini_session.json"),
        profile_path=str(tmp_path / "profile"),
    )

    sends = 0

    @contextmanager
    def fake_open(_path):
        raise SignedOut("Google sign-in required")
        yield

    def fake_refresh(_profile, _session, user=None):
        raise SignedOut("Google sign-in required")

    def fake_send(*_args, **_kwargs):
        nonlocal sends
        sends += 1
        raise AssertionError("send must not be called")

    monkeypatch.setattr(gemini_bridge, "open_session", fake_open)
    monkeypatch.setattr(gemini_bridge, "refresh_session", fake_refresh)
    monkeypatch.setattr(gemini_bridge, "send", fake_send)

    with pytest.raises(SignedOut):
        direct._deliver("hi")
    assert sends == 0


def test_stale_devtools_active_port_is_unlinked(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    port_file = profile / "DevToolsActivePort"
    port_file.write_text("46059\n/devtools/browser/stale\n", encoding="utf-8")
    session_path = tmp_path / "gemini_session.json"
    existed_at_spawn = []

    def fake_spawn(*_args, **_kwargs):
        existed_at_spawn.append(port_file.exists())
        return _DummyProc()

    monkeypatch.setattr(gemini_browser, "_spawn_chrome", fake_spawn)
    monkeypatch.setattr(gemini_browser, "_wait_for_port", lambda *a, **kw: 9222)
    monkeypatch.setattr(
        gemini_browser, "_page_ws_url", lambda *a, **kw: "ws://127.0.0.1:9222/page/1"
    )
    monkeypatch.setattr(
        gemini_browser,
        "extract_via_cdp",
        lambda *a, **kw: ("https://gemini.google.com/agent", _PAGE, _COOKIES),
    )
    real_client = httpx.Client
    monkeypatch.setattr(
        gemini_browser.httpx,
        "Client",
        lambda **kw: real_client(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="xsrf"))
        ),
    )

    assert gemini_browser.refresh_session(profile, session_path) == 2
    assert existed_at_spawn == [False]


def test_page_ws_url_rejects_non_loopback(monkeypatch):
    real_client = httpx.Client

    def fake_handler(_request):
        return httpx.Response(
            200,
            json=[{"type": "page", "webSocketDebuggerUrl": "ws://evil.example:9222/page/1"}],
        )

    monkeypatch.setattr(
        gemini_browser.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(fake_handler)),
    )
    with pytest.raises(Rejected, match="unexpected CDP WebSocket URL"):
        gemini_browser._page_ws_url(9222, timeout=1.0)

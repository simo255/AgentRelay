"""Google renews its login cookies as it answers. Losing them signs the relay out."""

import json
import os
from pathlib import Path

import httpx
import pytest

from agentRelay.bridges import gemini_session
from agentRelay.bridges.gemini_transport import Session, SignedOut

PAGE = 'window.WIZ_global_data = {"SNlM0e":"token","cfb2h":"bl","TuX5cc":"en"};'
LOGIN = [
    {"name": "__Secure-1PSID", "value": "main1", "domain": ".google.com", "path": "/"},
    {"name": "__Secure-3PSID", "value": "main3", "domain": ".google.com", "path": "/"},
    {"name": "__Secure-1PSIDTS", "value": "old", "domain": ".google.com", "path": "/"},
    {"name": "COMPASS", "value": "old", "domain": "gemini.google.com", "path": "/"},
]


def stored(path):
    cookies = json.loads(path.read_text(encoding="utf-8"))["cookies"]
    names = [item["name"] for item in cookies]
    assert len(names) == len(set(names)), "a renewed cookie must replace the old one"
    return {item["name"]: item["value"] for item in cookies}


@pytest.fixture
def google(tmp_path, monkeypatch):
    """A fake Google: set `google.page` or `google.answer` to the cookies it renews."""

    class Google:
        path = tmp_path / "session.json"
        page = []
        answer = []
        html = PAGE
        seen = []
        rotate = []

    fake = Google()
    fake.seen = []
    gemini_session.save(fake.path, Session("x", "c", "s"), LOGIN, {"bl": "bl", "locale": "en"})

    def handler(request):
        fake.seen.append((request.url.path, request.headers.get("cookie", "")))
        if request.url.path == "/RotateCookies" and fake.rotate:
            assert request.url.host == "accounts.google.com"
            assert "COMPASS" not in request.headers.get("cookie", "")
            fake.html = PAGE
            fake.page = []
            return httpx.Response(200, headers=[("set-cookie", c) for c in fake.rotate])
        if request.url.path == "/agent":
            return httpx.Response(
                200, text=fake.html, headers=[("set-cookie", c) for c in fake.page])
        if request.url.path.endswith("xsrfToken"):
            return httpx.Response(200, text="xsrf")
        return httpx.Response(200, headers=[("set-cookie", c) for c in fake.answer])

    real = httpx.Client
    monkeypatch.setattr(
        gemini_session.httpx, "Client",
        lambda **kw: real(transport=httpx.MockTransport(handler)))
    return fake


def ask(client):
    client.post("https://gemini.google.com/send")


def renew(value):
    return f"__Secure-1PSIDTS={value}; Domain=.google.com; Path=/; Secure; HttpOnly"


def test_cookies_renewed_by_the_page_are_used_and_saved(google):
    google.page = [renew("new"), "COMPASS=new; Path=/; Secure"]
    with gemini_session.open_session(google.path) as (client, _):
        assert stored(google.path)["__Secure-1PSIDTS"] == "new"
        ask(client)
    sent = google.seen[-1][1]
    assert "__Secure-1PSIDTS=new" in sent and "old" not in sent
    assert stored(google.path) == {
        "__Secure-1PSID": "main1", "__Secure-3PSID": "main3",
        "__Secure-1PSIDTS": "new", "COMPASS": "new"}


def test_cookies_renewed_by_the_answer_reach_the_next_message(google):
    google.answer = [renew("later")]
    with gemini_session.open_session(google.path) as (client, _):
        ask(client)
    with gemini_session.open_session(google.path):
        pass
    assert "__Secure-1PSIDTS=later" in google.seen[-1][1]


def test_cookies_are_saved_when_reading_the_answer_fails(google):
    google.answer = [renew("later")]
    with pytest.raises(ValueError):
        with gemini_session.open_session(google.path) as (client, _):
            ask(client)
            raise ValueError
    assert stored(google.path)["__Secure-1PSIDTS"] == "later"


def test_new_sign_in_during_a_message_is_not_overwritten(google):
    google.answer = [renew("later")]
    with gemini_session.open_session(google.path) as (client, _):
        ask(client)
        google.path.write_text("new sign-in", encoding="utf-8")
    assert google.path.read_text(encoding="utf-8") == "new sign-in"


def test_signed_out_page_leaves_the_file_alone(google):
    before = google.path.read_bytes()
    google.html = 'window.WIZ_global_data = {"cfb2h":"bl"};'
    google.page = [renew("bad")]
    with pytest.raises(SignedOut):
        with gemini_session.open_session(google.path):
            pass
    assert google.path.read_bytes() == before
    assert [p for p, _ in google.seen] == ["/agent", "/RotateCookies"]


def test_rotate_only_before_sending_and_save_expiry(google, caplog):
    caplog.set_level("INFO")
    google.html = 'window.WIZ_global_data = {"cfb2h":"bl"};'
    google.page = [renew("bad")]
    google.rotate = [renew("private-renewal") + "; Max-Age=3600"]
    with gemini_session.open_session(google.path) as (client, _):
        ask(client)
    assert [p for p, _ in google.seen] == [
        "/agent", "/RotateCookies", "/agent", "/_/BardChatUi/graphql/xsrfToken", "/send"
    ]
    assert "private-renewal" in google.seen[-1][1]
    assert "private-renewal" not in caplog.text
    assert "name=__Secure-1PSIDTS" in caplog.text
    _, cookies, _ = gemini_session.load(google.path)
    assert next(c for c in cookies if c["name"] == "__Secure-1PSIDTS")["expires"] > 0


def test_expiry_from_browser_and_session_cookies(google):
    items = [dict(LOGIN[0], expires=4102444800), dict(LOGIN[1], expires=-1),
             dict(LOGIN[2], expires=1)]
    gemini_session.save(google.path, Session("x", "c", "s"), items, {})
    with gemini_session.open_session(google.path):
        pass
    assert len(google.seen) == 2
    assert "1PSIDTS" not in google.seen[0][1]
    _, cookies, _ = gemini_session.load(google.path)
    assert [c["expires"] for c in cookies] == [4102444800, None]


def test_main_cookies_removed_by_google_are_not_lost(google):
    google.answer = ["__Secure-1PSID=; Domain=.google.com; Path=/; Max-Age=0"]
    with gemini_session.open_session(google.path) as (client, _):
        ask(client)
    assert stored(google.path)["__Secure-1PSID"] == "main1"


def test_session_deleted_during_a_message_stays_deleted(google):
    with gemini_session.open_session(google.path) as (client, _):
        ask(client)
        google.path.unlink()
    assert not google.path.exists()


def test_failed_session_replace_keeps_login_and_cleans_private_temp(google, monkeypatch):
    before = google.path.read_bytes()

    def fail_replace(source, destination):
        assert Path(source).parent == destination.parent
        if os.name == "posix":
            assert Path(source).stat().st_mode & 0o777 == 0o600
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        gemini_session.save(google.path, Session("x", "c", "s"), LOGIN, {})
    assert google.path.read_bytes() == before
    assert not list(google.path.parent.glob(".agentrelay-private-*"))

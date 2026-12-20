"""Offline session parsing tests. No browser and no Google access."""
import json

import httpx
import pytest
from direct import Rejected, Session
from session import (
    bootstrap,
    client_context,
    google_cookies,
    load,
    load_thread,
    parse_wiz,
    save,
    save_thread,
)


def test_parse_wiz_and_reject_signed_out():
    html = 'window.WIZ_global_data = {"SNlM0e":"token","cfb2h":"bl-test","TuX5cc":"en"};'
    assert parse_wiz(html)["SNlM0e"] == "token"
    with pytest.raises(Rejected, match="missing session data"):
        parse_wiz("<html>Sign in</html>")


def test_google_cookies_require_core_keys_and_ignore_other_sites():
    cookies = [
        {"name": "__Secure-1PSID", "value": "a", "domain": ".google.com"},
        {"name": "__Secure-3PSID", "value": "b", "domain": ".google.com"},
        {"name": "SID", "value": "c", "domain": ".example.com"},
    ]
    kept = google_cookies(cookies)
    assert {item["name"] for item in kept} == {"__Secure-1PSID", "__Secure-3PSID"}
    with pytest.raises(Rejected, match="cookies missing"):
        google_cookies(cookies[:1])


def test_bootstrap_uses_agent_page_and_xsrf():
    html = (
        'window.WIZ_global_data = {"SNlM0e":"token","cfb2h":"bl-live","TuX5cc":"fr"};'
        'graphqlSubscriptionChatTransportSubscription","sigvalue0123456789abcdef===="'
    )

    def handler(request):
        assert request.url.path.endswith("/graphql/xsrfToken")
        return httpx.Response(200, text="xsrf-token")

    cookies = [
        {"name": "__Secure-1PSID", "value": "a", "domain": ".google.com"},
        {"name": "__Secure-3PSID", "value": "b", "domain": ".google.com"},
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        session, kept, meta = bootstrap(client, html, cookies)
    assert session.xsrf == "xsrf-token" and session.signature.startswith("sigvalue")
    assert meta == {"bl": "bl-live", "locale": "fr"} and len(kept) == 2
    assert client_context("bl-live")


def test_bootstrap_rejects_missing_session_token():
    html = 'window.WIZ_global_data = {"cfb2h":"bl"}; accounts.google.com/ServiceLogin'
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        with pytest.raises(Rejected, match="sign-in required"):
            bootstrap(client, html, [])


def test_bootstrap_allows_signed_in_page_that_mentions_service_login():
    html = (
        'window.WIZ_global_data = {"SNlM0e":"token","cfb2h":"bl-live","TuX5cc":"en"};'
        'accounts.google.com/ServiceLogin'
    )

    def handler(request):
        return httpx.Response(200, text="xsrf-token")

    cookies = [
        {"name": "__Secure-1PSID", "value": "a", "domain": ".google.com"},
        {"name": "__Secure-3PSID", "value": "b", "domain": ".google.com"},
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        session, kept, meta = bootstrap(client, html, cookies)
    assert session.xsrf == "xsrf-token" and len(kept) == 2


def test_session_roundtrip(tmp_path):
    path = tmp_path / "session.json"
    cookies = [
        {"name": "__Secure-1PSID", "value": "a", "domain": ".google.com", "path": "/"},
        {"name": "__Secure-3PSID", "value": "b", "domain": ".google.com", "path": "/"},
    ]
    save_thread(path, "conv", "request", "response")
    save(path, Session("xsrf", "ctx", "sig"), cookies, {"bl": "bl", "locale": "en"})
    session, loaded, data = load(path)
    assert load_thread(path) == ("conv", "request", "response")
    assert session.xsrf == "xsrf" and data["bl"] == "bl"
    assert json.loads(path.read_text(encoding="utf-8"))["cookies"][0]["name"] == "__Secure-1PSID"
    assert loaded[1]["value"] == "b"

"""Dedicated Gemini Agent session. Never reads the user's daily browser profile."""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import httpx

from agentRelay.bridges.gemini_transport import AGENT, ORIGIN, Rejected, Session

XSRF_URL = ORIGIN + "/_/BardChatUi/graphql/xsrfToken"
DEFAULT_BL = "boq_gemini-web-uiserver_20261120.16_p0"
DEFAULT_SIGNATURE = "2//jkyLeqbh5nmFyM/1TSaWdaQv9jYNtCq858xN60Xi+M="
CAPABILITIES = (4, 33, 22, 6, 16, 19, 20, 38)
CORE_COOKIES = ("__Secure-1PSID", "__Secure-3PSID")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
HOME = Path.home() / ".agentrelay-gemini"
PROFILE = HOME / "profile"
SESSION_PATH = HOME / "session.json"
WIZ = re.compile(r"window\.WIZ_global_data\s*=\s*")
SIGNATURE = re.compile(
    r"graphqlSubscriptionChatTransportSubscription[\"']\s*[,:]\s*[\"']([A-Za-z0-9+/=_-]{24,80})[\"']"
)
PRELOAD = re.compile(r"<script[^>]*\bdata-bg3-relay-preload\b[^>]*>(.*?)</script>", re.DOTALL)


def latest_turn(html):
    """Return the conversation, request and response IDs of the last message in Gemini Agent.

    Agent has one discussion. A message that does not name the one before it replaces the
    whole discussion, so nothing may be sent when these IDs are unknown.
    """
    streams = {}
    try:
        for script in PRELOAD.findall(html):
            for event in json.loads(script).get("events", []):
                if event.get("kind") == "chunk":
                    streams[event["id"]] = streams.get(event["id"], "") + event["chunk"]
        (thread,) = [text for text in streams.values() if '"monothreadConversationTurns"' in text]
        (connection,) = [
            part["data"]["viewer"]["monothreadConversationTurns"] for part in json.loads(thread)
        ]
        turns = [edge["node"] for edge in connection["edges"]]
        if not turns:
            return "", "", ""
        last = max(turns, key=lambda turn: int(turn["requestTimestampMicros"]))
        ids = last["currentTurnIdentifiers"]
        found = ids["conversationId"], ids["requestId"], last["response"]["selectedResponseId"]
    except (KeyError, TypeError, ValueError) as exc:
        raise Rejected("current Agent discussion not found") from exc
    if not all(isinstance(value, str) and value for value in found):
        raise Rejected("current Agent discussion not found")
    return found


def encode_varint(value):
    out = bytearray()
    current = int(value)
    while True:
        byte = current & 0x7F
        current >>= 7
        out.append(byte | 0x80 if current else byte)
        if not current:
            return bytes(out)


def _pv(field, value):
    return encode_varint((field << 3) | 0) + encode_varint(value)


def _pb(field, data):
    return encode_varint((field << 3) | 2) + encode_varint(len(data)) + data


def _ps(field, text):
    return _pb(field, text.encode("utf-8"))


def _pp(field, values):
    return _pb(field, b"".join(encode_varint(v) for v in values))


def client_context(bl, locale="en-US", timezone="UTC"):
    raw = _pv(1, 1) + _ps(7, locale) + _pp(9, CAPABILITIES) + _pv(15, 1)
    raw += _ps(17, str(uuid.uuid4())) + _pb(18, _ps(1, bl)) + _ps(28, timezone)
    return base64.b64encode(raw).decode("ascii")


def parse_wiz(html):
    match = WIZ.search(html)
    if not match:
        raise Rejected("Agent page missing session data")
    data, _ = json.JSONDecoder().raw_decode(html, match.end())
    if not isinstance(data, dict):
        raise Rejected("Agent page session data invalid")
    return data


def google_cookies(cookies):
    kept = []
    for item in cookies:
        domain = str(item.get("domain") or "").lstrip(".").lower()
        name = str(item.get("name") or "")
        value = item.get("value")
        if domain not in {"google.com", "gemini.google.com"} or not name or value is None:
            continue
        kept.append(
            {
                "name": name,
                "value": str(value),
                "domain": item.get("domain") or domain,
                "path": item.get("path") or "/",
                "secure": bool(item.get("secure", True)),
                "httpOnly": bool(item.get("httpOnly", False)),
            }
        )
    names = {item["name"] for item in kept}
    if not all(key in names for key in CORE_COOKIES):
        raise Rejected("Google session cookies missing")
    return kept


def fetch_xsrf(client):
    response = client.get(
        XSRF_URL, headers={"Accept": "text/plain"}, timeout=20, follow_redirects=False
    )
    token = response.text.strip()
    if (
        response.status_code != 200
        or not token
        or token.startswith("<")
        or "\n" in token
        or len(token) > 512
    ):
        raise Rejected("GraphQL XSRF unavailable")
    return token


def bootstrap(client, html, cookies, conversation=""):
    wiz = parse_wiz(html)
    if not str(wiz.get("SNlM0e") or ""):
        raise Rejected("Google sign-in required")
    signature = SIGNATURE.search(html)
    bl = str(wiz.get("cfb2h") or DEFAULT_BL)
    locale = str(wiz.get("TuX5cc") or "en-US")
    session = Session(
        fetch_xsrf(client),
        client_context(bl, locale=locale),
        signature.group(1) if signature else DEFAULT_SIGNATURE,
        conversation,
    )
    return session, google_cookies(cookies), {"bl": bl, "locale": locale}


def save(path, session, cookies, meta):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "xsrf": session.xsrf,
        "client_context": session.client_context,
        "signature": session.signature,
        "conversation": session.conversation,
        "cookies": cookies,
        "bl": meta.get("bl", ""),
        "locale": meta.get("locale", ""),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def load(path=SESSION_PATH):
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    session = Session(
        data["xsrf"], data["client_context"], data["signature"], data.get("conversation") or ""
    )
    cookies = google_cookies(data.get("cookies") or [])
    if not all((session.xsrf, session.client_context, session.signature)):
        raise Rejected("saved session incomplete")
    return session, cookies, data


def apply_cookies(client, cookies):
    for item in cookies:
        client.cookies.set(
            item["name"], item["value"], domain=item["domain"], path=item.get("path") or "/"
        )


@contextmanager
def open_session(path=SESSION_PATH):
    session, cookies, data = load(path)
    with httpx.Client(trust_env=False, headers={"User-Agent": UA}, timeout=30) as client:
        apply_cookies(client, cookies)
        page = client.get(AGENT, follow_redirects=False, timeout=20)
        if page.is_redirect or page.status_code != 200 or str(page.url) != AGENT:
            raise Rejected("saved session cannot open Agent")
        conversation, request, response = latest_turn(page.text)
        refreshed, cookies, meta = bootstrap(client, page.text, cookies, conversation)
        save(path, refreshed, cookies, meta)
        apply_cookies(client, cookies)
        yield client, replace(refreshed, parent_request=request, parent_response=response)

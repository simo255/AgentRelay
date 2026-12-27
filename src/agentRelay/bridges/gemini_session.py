"""Dedicated Gemini Agent session. Never reads the user's daily browser profile."""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import quote

import httpx

from agentRelay.bridges.gemini_transport import AGENT, ORIGIN, Rejected, Session, SignedOut
from agentRelay.core.private_state import write_private_json

logger = logging.getLogger(__name__)

XSRF_URL = ORIGIN + "/_/BardChatUi/graphql/xsrfToken"
BATCHEXECUTE_URL = ORIGIN + "/_/BardChatUi/data/batchexecute"
MODE_CATEGORY_BY_INT: dict[int, str] = {
    1: "MODE_CATEGORY_FAST",
    2: "MODE_CATEGORY_THINKING",
    3: "MODE_CATEGORY_PRO",
    4: "MODE_CATEGORY_AUTO",
    5: "MODE_CATEGORY_FAST_DYNAMIC_THINKING",
    6: "MODE_CATEGORY_FLASH_LITE",
    7: "MODE_CATEGORY_FLASH_PLUS",
    8: "MODE_CATEGORY_ULTRA",
}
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


MAX_SAVED_THREADS = 500


def thread_path(path):
    """AgentRelay's own discussion, next to the session file so a new sign-in keeps it."""
    return Path(path).with_suffix(".thread.json")


def threads_path(path):
    """Isolated per-chat Gemini discussions, kept next to the session file across sign-ins."""
    return Path(path).with_suffix(".threads.json")


def _read_threads(path) -> dict[str, dict]:
    file = threads_path(path)
    if not file.is_file():
        return {}
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Rejected("saved discussion unreadable") from exc
    if not isinstance(data, dict):
        raise Rejected("saved discussion unreadable")
    return data


def load_thread(path, thread_key: str | None = None):
    """Return the IDs of the last answered message, or empty ones to open a new discussion."""
    if thread_key:
        threads = _read_threads(path)
        data = threads.get(thread_key)
        if data is None:
            return "", "", ""
        if not isinstance(data, dict):
            raise Rejected("saved discussion unreadable")
        try:
            found = data["conversation"], data["request"], data["response"]
        except (KeyError, TypeError) as exc:
            raise Rejected("saved discussion unreadable") from exc
        if not all(isinstance(value, str) and value for value in found):
            raise Rejected("saved discussion unreadable")
        return found
    file = thread_path(path)
    if not file.is_file():
        return "", "", ""
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
        found = data["conversation"], data["request"], data["response"]
    except (KeyError, TypeError, ValueError) as exc:
        raise Rejected("saved discussion unreadable") from exc
    if not all(isinstance(value, str) and value for value in found):
        raise Rejected("saved discussion unreadable")
    return found


def save_thread(path, conversation, request, response, thread_key: str | None = None):
    if thread_key:
        threads = _read_threads(path)
        threads[thread_key] = {
            "conversation": conversation,
            "request": request,
            "response": response,
            "updated_at": time.time(),
        }
        if len(threads) > MAX_SAVED_THREADS:
            keep = sorted(
                threads.items(),
                key=lambda item: float(item[1].get("updated_at") or 0.0)
                if isinstance(item[1], dict) else 0.0,
                reverse=True,
            )[:MAX_SAVED_THREADS]
            threads = dict(keep)
        write_private_json(threads_path(path), threads)
        return
    write_private_json(thread_path(path), {
        "conversation": conversation, "request": request, "response": response,
    })


def delete_thread(path, thread_key: str) -> bool:
    if not thread_key or not threads_path(path).is_file():
        return False
    threads = _read_threads(path)
    if thread_key not in threads:
        return False
    threads.pop(thread_key, None)
    write_private_json(threads_path(path), threads)
    return True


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


def client_context(
    bl,
    locale="en-US",
    timezone="UTC",
    *,
    mode_category_num: int = 1,
    thinking_level_num: int = 0,
    mode_id: str = "",
):
    raw = _pv(1, 1)
    if mode_id:
        raw += _ps(5, mode_id)
    raw += _ps(7, locale) + _pp(9, CAPABILITIES) + _pv(15, mode_category_num)
    if thinking_level_num > 0:
        raw += _pv(16, thinking_level_num)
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
        expires = item.get("expires")
        if expires is not None and expires != -1 and expires <= time.time():
            continue
        kept.append(
            {
                "name": name,
                "value": str(value),
                "domain": item.get("domain") or domain,
                "path": item.get("path") or "/",
                "secure": bool(item.get("secure", True)),
                "httpOnly": bool(item.get("httpOnly", False)),
                "expires": None if expires == -1 else expires,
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


def _parse_available_models(raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, list):
        return ()
    models: list[tuple[str, str]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            cat, mid = str(item[0] or "").strip(), str(item[1] or "").strip()
            if cat and mid:
                models.append((cat, mid))
    return tuple(models)


def fetch_available_models(client, session: Session) -> tuple[tuple[str, str], ...]:
    """Query batchexecute otAQ7b to discover the account's modeIds by category.

    Adapted from https://github.com/xsser/agx.
    """
    if not session.bl:
        return ()
    try:
        reqid = str(int(time.time() * 1000) % 900000 + 100000)
        locale = session.locale or "en-US"
        url = (
            f"{BATCHEXECUTE_URL}?rpcids=otAQ7b&source-path=/agent"
            f"&bl={quote(session.bl, safe='')}&hl={quote(locale, safe='')}"
            f"&_reqid={reqid}&rt=c"
        )
        if session.f_sid:
            url += f"&f.sid={quote(session.f_sid, safe='')}"
        form: dict[str, str] = {
            "f.req": json.dumps([[["otAQ7b", "[]", None, "generic"]]], separators=(",", ":"))
        }
        if session.snlm0e:
            form["at"] = session.snlm0e
        response = client.post(
            url,
            data=form,
            headers={
                "Origin": ORIGIN,
                "Referer": AGENT,
                "X-Same-Domain": "1",
            },
            follow_redirects=False,
            timeout=20,
        )
        if response.status_code != 200:
            return ()
        text = response.text.removeprefix(")]}'").strip()
        models: list[tuple[str, str]] = []
        for line in text.splitlines():
            s = line.strip()
            if not s.startswith("["):
                continue
            try:
                row = json.loads(s)
            except ValueError:
                continue
            if not isinstance(row, list):
                continue
            for entry in row:
                if (
                    isinstance(entry, list)
                    and len(entry) >= 3
                    and entry[0] == "wrb.fr"
                    and entry[1] == "otAQ7b"
                    and entry[2]
                ):
                    try:
                        data = json.loads(entry[2])
                    except (TypeError, ValueError):
                        continue
                    if not (
                        isinstance(data, list)
                        and len(data) > 15
                        and isinstance(data[15], list)
                    ):
                        continue
                    for item in data[15]:
                        if not (isinstance(item, list) and len(item) >= 3):
                            continue
                        mid = str(item[0] or "").strip()
                        if not mid:
                            continue
                        if len(item) > 17 and isinstance(item[17], int):
                            cat = MODE_CATEGORY_BY_INT.get(item[17], "")
                            if cat:
                                models.append((cat, mid))
        return tuple(models)
    except Exception:
        return ()


def save_available_models(path, models: tuple[tuple[str, str], ...]) -> None:
    """Persist discovered otAQ7b modeIds into session.json without clobbering cookies."""
    path = Path(path)
    if not models or not path.is_file():
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        data["available_models"] = [[cat, mid] for cat, mid in models]
        write_private_json(path, data)
    except (OSError, ValueError) as exc:
        logger.warning("Gemini available_models not saved: %s", type(exc).__name__)


def bootstrap(client, html, cookies):
    wiz = parse_wiz(html)
    snlm0e = str(wiz.get("SNlM0e") or "")
    if not snlm0e:
        raise SignedOut("Google sign-in required")
    signature = SIGNATURE.search(html)
    bl = str(wiz.get("cfb2h") or DEFAULT_BL)
    locale = str(wiz.get("TuX5cc") or "en-US")
    f_sid = str(wiz.get("FdrFJe") or "")
    session = Session(
        fetch_xsrf(client),
        client_context(bl, locale=locale),
        signature.group(1) if signature else DEFAULT_SIGNATURE,
        upload_feed=str(wiz.get("qKIAYe") or ""),
        upload_pctx=str(wiz.get("Ylro7b") or ""),
        upload_url=str(wiz.get("h1eoVe") or ""),
        bl=bl,
        locale=locale,
        f_sid=f_sid,
        snlm0e=snlm0e,
    )
    return session, google_cookies(cookies), {"bl": bl, "locale": locale}


def save(path, session, cookies, meta):
    payload: dict[str, object] = {
        "xsrf": session.xsrf,
        "client_context": session.client_context,
        "signature": session.signature,
        "upload_feed": session.upload_feed,
        "upload_pctx": session.upload_pctx,
        "upload_url": session.upload_url,
        "cookies": cookies,
        "bl": meta.get("bl", "") or session.bl,
        "locale": meta.get("locale", "") or session.locale,
    }
    if session.available_models:
        payload["available_models"] = [[cat, mid] for cat, mid in session.available_models]
    write_private_json(path, payload)


def load(path=SESSION_PATH):
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    session = Session(
        data["xsrf"],
        data["client_context"],
        data["signature"],
        upload_feed=str(data.get("upload_feed") or ""),
        upload_pctx=str(data.get("upload_pctx") or ""),
        upload_url=str(data.get("upload_url") or ""),
        bl=str(data.get("bl") or ""),
        locale=str(data.get("locale") or "en-US"),
        available_models=_parse_available_models(data.get("available_models")),
    )
    cookies = google_cookies(data.get("cookies") or [])
    if not all((session.xsrf, session.client_context, session.signature)):
        raise Rejected("saved session incomplete")
    return session, cookies, data


def apply_cookies(client, cookies):
    for item in cookies:
        domain = item["domain"]
        expires = item.get("expires")
        if expires == -1:
            expires = None
        client.cookies.jar.set_cookie(Cookie(
            version=0, name=item["name"], value=item["value"], port=None,
            port_specified=False, domain=domain, domain_specified=domain.startswith("."),
            domain_initial_dot=domain.startswith("."), path=item.get("path") or "/",
            path_specified=True, secure=item.get("secure", True), expires=expires,
            discard=expires is None, comment=None, comment_url=None,
            rest={"HttpOnly": None} if item.get("httpOnly") else {},
        ))


def renewed_cookies(client, cookies):
    """The cookies as Google last set them. It replaces the short-lived ones as it answers."""
    current = []
    for cookie in client.cookies.jar:
        item = {
            "name": cookie.name,
            "domain": cookie.domain,
            "path": cookie.path,
            "secure": cookie.secure,
            "httpOnly": cookie.has_nonstandard_attr("HttpOnly"),
            "expires": cookie.expires,
        }
        current.append({**item, "value": cookie.value})
    try:
        return google_cookies(current)
    except Rejected:
        # Never replace a login that works with one that lacks its main cookies.
        return cookies


def _content(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _bootstrap_page(client, cookies):
    page = client.get(AGENT, follow_redirects=False, timeout=20)
    if page.is_redirect:
        raise SignedOut("Google sign-in required")
    if page.status_code != 200 or str(page.url) != AGENT:
        raise Rejected("saved session cannot open Agent")
    return bootstrap(client, page.text, cookies)


def _refresh(client, cookies):
    try:
        return _bootstrap_page(client, cookies)
    except SignedOut:
        # Discard cookies from the signed-out page. Never retry a user message.
        client.cookies.clear()
        apply_cookies(client, cookies)
        response = client.post(
            "https://accounts.google.com/RotateCookies",
            headers={"Origin": "https://accounts.google.com", "Content-Type": "application/json"},
            content='[000,"-0000000000000000000"]',
            follow_redirects=False, timeout=15,
        )
        logger.info("Gemini rotation status=%s cookies=%s", response.status_code,
                    [c.name for c in response.cookies.jar
                     if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", c.name)])
        if response.status_code != 200 or not response.cookies:
            raise
        return _bootstrap_page(client, cookies)


@contextmanager
def open_session(path=SESSION_PATH, *, thread_key: str | None = None):
    path = Path(path)
    on_disk = _content(path)
    saved_session, cookies, _ = load(path)
    conversation, request, response = (
        load_thread(path, thread_key=thread_key) if thread_key else load_thread(path)
    )
    with httpx.Client(trust_env=False, headers={"User-Agent": UA}, timeout=30) as client:
        apply_cookies(client, cookies)
        refreshed, cookies, meta = _refresh(client, cookies)
        if saved_session.available_models and not refreshed.available_models:
            refreshed = replace(refreshed, available_models=saved_session.available_models)

        def keep(stage="answer"):
            nonlocal on_disk, cookies
            # The user may have signed in again meanwhile: their new file wins.
            if _content(path) == on_disk:
                updated = renewed_cookies(client, cookies)
                save(path, refreshed, updated, meta)
                for item in updated:
                    if item not in cookies and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["name"]):
                        logger.info("Gemini cookie updated stage=%s name=%s expires=%s",
                                    stage, item["name"], item["expires"])
                cookies = updated
                on_disk = _content(path)

        keep("login")
        try:
            yield client, replace(
                refreshed,
                conversation=conversation,
                parent_request=request,
                parent_response=response,
            )
        except SignedOut:
            raise
        except BaseException:
            _keep_quietly(keep)
            raise
        else:
            _keep_quietly(keep)


def _keep_quietly(keep):
    """The message was already sent, so a file error here must not hide its result."""
    try:
        keep()
    except OSError as exc:
        logger.warning("Gemini session not saved: %s", type(exc).__name__)

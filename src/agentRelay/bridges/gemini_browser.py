"""Refresh the Gemini Agent session from a persistent local Chrome profile."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from websockets.sync.client import connect as ws_connect

from agentRelay.bridges.gemini_session import (
    UA,
    apply_cookies,
    bootstrap,
    google_cookies,
    renewed_cookies,
    save,
)
from agentRelay.bridges.gemini_transport import AGENT, Rejected, SignedOut

logger = logging.getLogger(__name__)
_DEVTOOLS_RE = re.compile(r"DevTools listening on ws://127\.0\.0\.1:(\d+)/")
_COOKIE_URLS = ("https://gemini.google.com/", "https://google.com/")
_MIN_REFRESH_INTERVAL_SEC = 30.0
_last_refresh: dict[Path, tuple[float, int]] = {}


def parse_devtools_port(line: str) -> int | None:
    match = _DEVTOOLS_RE.search(line)
    return int(match.group(1)) if match else None


def _path(url: str) -> str:
    return urlparse(url).path.rstrip("/") or "/"


@contextmanager
def _renew_lock(session_path: Path):
    """Serialize concurrent Chrome profile refreshes on POSIX."""
    if os.name != "posix":
        yield
        return
    import fcntl

    lock_path = session_path.with_name(f"{session_path.name}.renew.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _build_env(user: str | None) -> dict[str, str] | None:
    if not user or os.name != "posix":
        return None
    import pwd

    entry = pwd.getpwnam(user)
    env = dict(os.environ)
    env["HOME"] = entry.pw_dir
    env["USER"] = entry.pw_name
    env["LOGNAME"] = entry.pw_name
    return env


def _spawn_chrome(chrome: str, profile: Path, user: str | None) -> subprocess.Popen[str]:
    cmd = [
        chrome,
        "--headless=new",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
        "about:blank",
    ]
    kwargs: dict[str, object] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    if user and os.name == "posix":
        kwargs["user"] = user
        kwargs["group"] = user
        kwargs["env"] = _build_env(user)
    return subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]


def _wait_for_port(proc: subprocess.Popen[str], profile: Path, timeout: float) -> int:
    found: list[int] = []

    def _read_stderr() -> None:
        if not proc.stderr:
            return
        for line in proc.stderr:
            port = parse_devtools_port(line)
            if port and not found:
                found.append(port)

    reader = threading.Thread(target=_read_stderr, daemon=True)
    reader.start()

    port_file = profile / "DevToolsActivePort"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found:
            return found[0]
        if port_file.is_file():
            try:
                first = port_file.read_text(encoding="utf-8").splitlines()[0].strip()
                if first.isdigit():
                    return int(first)
            except (OSError, IndexError):
                pass
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    raise Rejected("Chrome did not expose a debugging port")


def _validate_ws_url(ws_url: str, port: int) -> str:
    prefix = f"ws://127.0.0.1:{port}/"
    if not ws_url.startswith(prefix):
        raise Rejected("unexpected CDP WebSocket URL")
    return ws_url


def _page_ws_url(port: int, timeout: float) -> str:
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=5) as client:
        while time.monotonic() < deadline:
            try:
                resp = client.get(f"{base}/json")
                if resp.status_code == 200:
                    targets = resp.json()
                    for target in targets:
                        ws_url = target.get("webSocketDebuggerUrl")
                        if target.get("type") == "page" and isinstance(ws_url, str) and ws_url:
                            return _validate_ws_url(ws_url, port)
                    created = client.put(f"{base}/json/new?about:blank")
                    if created.status_code == 200:
                        data = created.json()
                        ws_url = data.get("webSocketDebuggerUrl")
                        if isinstance(ws_url, str) and ws_url:
                            return _validate_ws_url(ws_url, port)
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.2)
    raise Rejected("no Chrome page target available")


class _CDP:
    def __init__(self, ws) -> None:
        self._ws = ws
        self._next_id = 1

    def call(self, method: str, params: dict | None = None, timeout: float = 20) -> dict:
        call_id = self._next_id
        self._next_id += 1
        message: dict[str, object] = {"id": call_id, "method": method}
        if params:
            message["params"] = params
        self._ws.send(json.dumps(message))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.1, deadline - time.monotonic())
            raw = self._ws.recv(timeout=remaining)
            data = json.loads(raw)
            if data.get("id") != call_id:
                continue
            if "error" in data:
                raise Rejected(f"CDP error for {method}")
            return data.get("result") or {}
        raise Rejected(f"CDP timeout for {method}")


def extract_via_cdp(ws_url: str, timeout: float) -> tuple[str, str, list[dict]]:
    """Open Gemini Agent over CDP and return (final_url, html, cookies)."""
    with ws_connect(ws_url, max_size=16 * 1024 * 1024, open_timeout=10) as ws:
        cdp = _CDP(ws)
        cdp.call("Page.enable", timeout=10)
        cdp.call("Page.navigate", {"url": AGENT}, timeout=15)

        deadline = time.monotonic() + timeout
        final_url = ""
        while time.monotonic() < deadline:
            result = cdp.call(
                "Runtime.evaluate",
                {
                    "expression": (
                        "JSON.stringify({url: location.href, ready: document.readyState,"
                        " wiz: Boolean(window.WIZ_global_data)})"
                    ),
                    "returnByValue": True,
                },
                timeout=10,
            )
            value = (result.get("result") or {}).get("value")
            if isinstance(value, str):
                state = json.loads(value)
                final_url = str(state.get("url") or "")
                parsed = urlparse(final_url)
                if parsed.hostname and parsed.hostname != "gemini.google.com":
                    raise SignedOut("Google sign-in required")
                if state.get("ready") == "complete" and state.get("wiz"):
                    break
            time.sleep(0.3)

        if _path(final_url) != "/agent":
            raise SignedOut("Google sign-in required")

        html_res = cdp.call(
            "Runtime.evaluate",
            {"expression": "document.documentElement.outerHTML", "returnByValue": True},
            timeout=15,
        )
        html = (html_res.get("result") or {}).get("value")
        if not isinstance(html, str) or not html:
            raise Rejected("Agent page HTML unavailable")

        cookie_res = cdp.call("Network.getCookies", {"urls": list(_COOKIE_URLS)}, timeout=15)
        cookies = cookie_res.get("cookies")
        if not isinstance(cookies, list):
            raise Rejected("Chrome cookies unavailable")
        return final_url, html, cookies


def _stop_chrome(proc: subprocess.Popen[str]) -> None:
    if os.name == "posix":
        pid = getattr(proc, "pid", None)
        if pid is not None:
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if pid is not None:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait(timeout=5)
        return
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def refresh_session(
    profile: Path,
    session_path: Path,
    chrome: str = "google-chrome-stable",
    user: str | None = None,
    timeout: float = 30.0,
) -> int:
    """Refresh session_path using the persistent Chrome profile."""
    profile = Path(profile)
    session_path = Path(session_path)
    key = session_path.resolve()
    with _renew_lock(session_path):
        previous = _last_refresh.get(key)
        if (
            previous is not None
            and session_path.is_file()
            and time.monotonic() - previous[0] < _MIN_REFRESH_INTERVAL_SEC
        ):
            logger.info("Gemini session refreshed recently; reusing it")
            return previous[1]

        (profile / "DevToolsActivePort").unlink(missing_ok=True)
        proc = _spawn_chrome(chrome, profile, user)
        try:
            port = _wait_for_port(proc, profile, min(20.0, timeout))
            ws_url = _page_ws_url(port, min(15.0, timeout))
            final_url, html, raw_cookies = extract_via_cdp(ws_url, timeout)
        finally:
            _stop_chrome(proc)

        if _path(final_url) != "/agent":
            raise SignedOut("Google sign-in required")

        kept = google_cookies(raw_cookies)
        with httpx.Client(trust_env=False, headers={"User-Agent": UA}, timeout=30) as client:
            apply_cookies(client, kept)
            session, kept, meta = bootstrap(client, html, kept)
            kept = renewed_cookies(client, kept)
        save(session_path, session, kept, meta)
        count = len(kept)
        _last_refresh[key] = (time.monotonic(), count)
        return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="Chrome user-data-dir")
    parser.add_argument("--session", type=Path, required=True, help="Output session JSON path")
    parser.add_argument("--chrome", default="google-chrome-stable", help="Chrome binary")
    parser.add_argument("--user", default=None, help="POSIX user to run Chrome as")
    parser.add_argument("--timeout", type=float, default=30.0, help="Navigation timeout (seconds)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        count = refresh_session(
            profile=args.profile,
            session_path=args.session,
            chrome=args.chrome,
            user=args.user,
            timeout=args.timeout,
        )
        logger.info("Gemini session renewed cookies=%d", count)
        return 0
    except SignedOut:
        logger.error("Gemini session signed out")
        return 2
    except Rejected as exc:
        logger.error("Gemini session renewal rejected: %s", exc)
        return 1
    except Exception as exc:
        logger.error("Gemini session renewal failed: %s", type(exc).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main())

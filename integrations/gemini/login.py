"""Open a normal Chrome window so the owner can sign in to Gemini Agent."""
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from direct import AGENT, Rejected
from playwright.sync_api import sync_playwright
from session import (
    HOME,
    PROFILE,
    SESSION_PATH,
    UA,
    apply_cookies,
    bootstrap,
    google_cookies,
    renewed_cookies,
    save,
)

WAIT_SEC = 300
CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")


def _path(url):
    parsed = urlparse(url)
    return parsed.path.rstrip("/") or "/"


def _chrome_pids(profile):
    marker = str(Path(profile).resolve()).lower()
    result = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
         "Select-Object -ExpandProperty CommandLine"],
        capture_output=True, text=True, check=False,
    )
    return marker in (result.stdout or "").lower()


def _launch(profile, extra=()):
    if not CHROME.is_file():
        raise Rejected("Google Chrome is not installed")
    return subprocess.Popen(
        [str(CHROME), f"--user-data-dir={profile}", "--no-first-run",
         "--no-default-browser-check", "--disable-sync", *extra, AGENT],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _wait_closed(profile, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _chrome_pids(profile):
            return
        time.sleep(1)
    raise Rejected("sign-in timed out")


def _harvest(profile, session_path):
    port_file = Path(profile) / "DevToolsActivePort"
    port_file.unlink(missing_ok=True)
    proc = _launch(profile, ("--remote-debugging-port=0",))
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not port_file.is_file():
            time.sleep(0.2)
        if not port_file.is_file():
            raise Rejected("could not read the signed-in session")
        port = port_file.read_text(encoding="utf-8").splitlines()[0].strip()
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(AGENT, wait_until="domcontentloaded")
            page.wait_for_timeout(2000)
            if _path(page.url) != "/agent":
                raise Rejected("signed-in window is not Gemini Agent")
            html = page.content()
            cookies = context.cookies(["https://gemini.google.com", "https://google.com"])
            kept = google_cookies(cookies)
            with httpx.Client(trust_env=False, headers={"User-Agent": UA}) as client:
                apply_cookies(client, kept)
                session, kept, meta = bootstrap(client, html, kept)
                kept = renewed_cookies(client, kept)
            save(session_path, session, kept, meta)
            browser.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _chrome_pids(profile):
            time.sleep(0.5)


def login(profile=PROFILE, session_path=SESSION_PATH):
    HOME.mkdir(parents=True, exist_ok=True)
    Path(profile).mkdir(parents=True, exist_ok=True)
    if _chrome_pids(profile):
        raise Rejected("dedicated Chrome is already open")
    print("A normal Chrome window will open.", flush=True)
    print("Sign in to Google yourself in that window.", flush=True)
    print("Do not paste a password, cookie, or token into this terminal.", flush=True)
    print("Open Gemini Agent at https://gemini.google.com/agent.", flush=True)
    print("When the Agent page is visible, close that Chrome window.", flush=True)
    _launch(profile)
    time.sleep(2)
    if not _chrome_pids(profile):
        raise Rejected("Chrome did not stay open")
    _wait_closed(profile, WAIT_SEC)
    print("Sign-in window closed. Saving the Agent session.", flush=True)
    _harvest(profile, session_path)
    print("Agent session saved.", flush=True)
    return session_path


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--harvest", action="store_true")
    args = parser.parse_args()
    try:
        if args.harvest:
            if _chrome_pids(PROFILE):
                raise Rejected("dedicated Chrome is already open")
            _harvest(PROFILE, SESSION_PATH)
            print("Agent session saved.", flush=True)
        else:
            login()
    except Rejected as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(f"sign-in failed: {type(exc).__name__}") from None

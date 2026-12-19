"""Short-lived official Muse client. Run isolated, with session data on stdin."""

import json
import select
import sys
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def main():
    vm, cookie = json.loads(sys.stdin.readline())
    origin = "https://muse.ai"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(chromium_sandbox=True)
        context = browser.new_context()
        cookies = []
        for item in cookie.split(";"):
            name, sep, value = item.strip().partition("=")
            if sep and name:
                cookies.append(dict(name=name, value=value, url=origin + "/", secure=True))
        context.add_cookies(cookies)
        page = context.new_page()

        def response(r):
            if urlsplit(r.url).path == "/api/hatch/vm/wake":
                print("wake", r.status, flush=True)

        page.on("response", response)
        page.goto(origin, wait_until="domcontentloaded", timeout=20000)
        if not page.evaluate("id => window.__HATCH_GATEWAY_INIT__?.vmName === id", vm):
            print("login required", flush=True)
            return 2
        print("session ready", flush=True)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if select.select([sys.stdin], [], [], 0)[0]:
                break
            page.wait_for_timeout(1000)
        browser.close()
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(type(exc).__name__, flush=True)
        sys.exit(1)

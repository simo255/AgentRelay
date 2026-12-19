"""One-off diagnostic for the isolated Muse browser. Output metadata only."""

import json
import sys
import time
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


def check():
    vm, header = json.loads(sys.stdin.readline())
    origin = "https://muse.ai"
    original = dict(p.strip().split("=", 1) for p in header.split(";") if "=" in p)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(chromium_sandbox=True)
        ctx = browser.new_context()
        ctx.add_cookies(
            [dict(name=k, value=v, url=origin + "/", secure=True) for k, v in original.items()]
        )
        page = ctx.new_page()
        responses = []
        page.on(
            "response", lambda r: responses.append(r) if r.url.startswith(origin + "/") else None
        )
        page.goto(origin, wait_until="domcontentloaded")
        if not page.evaluate("vm => window.__HATCH_GATEWAY_INIT__?.vmName === vm", vm):
            return 2
        page.wait_for_timeout(8000)
        print(
            "check",
            page.evaluate("""async () => {
            const r = await fetch('/api/auth/check', {method:'POST', credentials:'include',
              headers:{'Content-Type':'application/json'}, body:'{}', redirect:'error'})
            return [r.status, r.ok && (await r.json()).ok === true]
        }"""),
        )
        for r in responses:
            path = urlsplit(r.url).path
            names = [s.split("=", 1)[0] for s in r.header_values("set-cookie")]
            if (
                path
                in (
                    "/",
                    "/api/auth/check",
                    "/api/hatch/token",
                    "/api/hatch/vm/wake",
                    "/api/hatch/lease-vm",
                )
                or names
            ):
                print(
                    path
                    if path
                    in (
                        "/",
                        "/api/auth/check",
                        "/api/hatch/token",
                        "/api/hatch/vm/wake",
                        "/api/hatch/lease-vm",
                    )
                    else "other",
                    r.status,
                    [k for k in names if k in ("hatch_sess", "hatch_gw")],
                )
        for c in ctx.cookies(origin):
            k = c["name"]
            if k in ("hatch_sess", "hatch_gw"):
                print(
                    k,
                    "changed",
                    c["value"] != original.get(k),
                    "expires_in_days",
                    round((c["expires"] - time.time()) / 86400, 3) if c["expires"] > 0 else None,
                )
        browser.close()
        return 0


if __name__ == "__main__":
    try:
        sys.exit(check())
    except Exception as exc:
        print(type(exc).__name__)
        sys.exit(1)

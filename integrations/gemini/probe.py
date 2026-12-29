"""Single synthetic task, isolated SQLite relay, loopback-only browser handoff."""
import asyncio
import html
import secrets
import tempfile
from pathlib import Path

from aiohttp import web

from agentRelay.bridges.inbox_bridge import InboxBridge
from agentRelay.config import Settings
from agentRelay.main import create_app


class ProbeBridge(InboxBridge):
    def __init__(self):
        super().__init__("gemini")
        self.pending = asyncio.Queue(maxsize=1)

    async def wake(self, task):
        self.pending.put_nowait(task)
        result = await super().wake(task)
        result.delivery_method = "gemini_agent_probe"
        result.detail = "Awaiting verified Agent browser"
        return result


async def run(root):
    app = create_app(Settings(
        _env_file=None, hub_api_token=secrets.token_urlsafe(), ui_username="probe",
        hub_oauth_admin_password=secrets.token_urlsafe(), ui_password=secrets.token_urlsafe(),
        database_url="sqlite+aiosqlite:///:memory:", files_path=str(root / "files"),
        oauth_state_path=str(root / "oauth"), mcp_subscriptions_path=str(root / "subs"),
        muse_ws_bundle="", muse_session_path="", relay_socket="", mausbot_webhook_url="",
        openbot_webhook_url="", dots_event_webhook_url="", alerts_enabled=False,
    ))
    router = app.state.router
    bridge = ProbeBridge()
    router.bridges["gemini"] = bridge
    path = "/" + secrets.token_urlsafe(24)
    tag = "AR-" + secrets.token_hex(6)
    question = (
        "One-time read-only test. Open https://example.com/ and "
        "https://www.iana.org/help/example-domains "
        "using public web access. Report each page's main heading in order. No private apps, "
        "account changes, schedules or messages. Reply on one line with the code " + tag +
        " followed by a space, the first heading, a vertical bar, and the second heading."
    )
    answer = asyncio.get_running_loop().create_future()
    connected = asyncio.Event()
    claimed = False

    async def receive(request):
        nonlocal claimed
        if request.method == "POST":
            value = (await request.post()).get("reply", "").strip()
            if not claimed or answer.done() or not value.startswith(tag + " "):
                raise web.HTTPConflict()
            answer.set_result(value)
            return web.Response(text="Received")
        if claimed:
            raise web.HTTPGone()
        claimed = True
        connected.set()
        task = await asyncio.wait_for(bridge.pending.get(), 60)
        return web.Response(
            content_type="text/html",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'none'; form-action 'self'; frame-ancestors 'none'"
                ),
            },
            text=f'<main><h1>AgentRelay probe</h1><p>{html.escape(task.instructions)}</p>'
                 '<form method="post"><label>Agent reply<input name="reply"></label>'
                 '<button>Return result</button></form></main>')

    site = web.Application(client_max_size=4096)
    site.router.add_get(path, receive, allow_head=False)
    site.router.add_post(path, receive)
    runner = web.AppRunner(site, access_log=None)
    async with app.router.lifespan_context(app):
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        try:
            print(f"http://127.0.0.1:{runner.addresses[0][1]}{path}", flush=True)
            await asyncio.wait_for(connected.wait(), 180)
            print("Worker waiting, assigning task in two seconds", flush=True)
            await asyncio.sleep(2)
            task, delivery = await router.assign_task("mausbot", "gemini", "Public web probe",
                                                      question, notify_origin=False)
            print(task.id, delivery.delivery_method, flush=True)
            value = await asyncio.wait_for(answer, 480)
            expected = ["example domain", "example domains"]
            headings = [s.strip().casefold() for s in value[len(tag):].split("|")]
            status = "completed" if headings == expected else "failed"
            await router.submit_task(task.id, "gemini", value, status=status)
            saved = await router.repository.get_task(task.id)
            print(saved.status, saved.result, flush=True)
            if saved.status != "completed":
                raise SystemExit(1)
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(Path(directory)))


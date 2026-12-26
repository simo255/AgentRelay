"""Files that any agent sends with the file_send tool."""

import asyncio
import base64
import functools
import threading
import time

import httpx
import pytest
from test_files import PNG

from agentRelay import files as files_module
from agentRelay.auth import AuthenticatedPrincipal, current_principal
from agentRelay.core.router import CHAT_TIMEOUT
from agentRelay.files import MAX_FILES, TOO_LARGE, download, file_link, named, with_links
from agentRelay.mcp_server import server as server_module

HEADERS = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def tools(app_instance):
    return app_instance.state.mcp_bundle


async def chat(app, agent="dots"):
    """A message written in OpenBot, whose reply returns through the gateway."""
    task, _ = await app.state.router.assign_task(
        "mausbot", agent, "t", "Make a file", wake_target=False, notify_origin=False,
        app="openbot",
    )
    return task.id


@pytest.mark.parametrize("agent", ["dots", "gemini", "muse", "grok", "duet"])
async def test_every_agent_can_send_a_file(app_instance, client, tools, agent):
    task_id = await chat(app_instance, agent)
    sent = await tools.file_send(
        agent, task_id, "cat.png", base64_data=base64.b64encode(PNG).decode()
    )
    assert sent["sent"] is True and "task_submit" in sent["next_action"]
    await tools.file_send(agent, task_id, "notes.md", text="# Été")
    await tools.task_submit(task_id, agent, "Here they are")

    # What the OpenBot gateway reads and shows.
    reply = await client.get(
        f"/api/tasks/{task_id}/wait", headers={"Authorization": "Bearer test-secret-token"}
    )
    text, image, notes = reply.json()["result"].split("\n\n")
    assert text == "Here they are"
    assert image.startswith("![cat.png](http://testserver/files/")
    assert (await client.get(image.split("(")[1][:-1])).content == PNG
    assert notes.startswith("[notes.md](")
    assert (await client.get(notes.split("(")[1][:-1])).text == "# Été"


async def test_link_already_in_the_answer_is_not_repeated(app_instance, tools):
    task_id = await chat(app_instance)
    link = (await tools.file_send("dots", task_id, "a.txt", text="x"))["links"][0]
    done = await tools.task_submit(task_id, "dots", f"See {link}.")
    assert done["result"] == f"See {link}."


async def test_upload_from_the_agents_computer(app_instance, client, tools):
    task_id = await chat(app_instance, "gemini")
    slot = await tools.file_send("gemini", task_id, "my report.pdf")
    url = slot["upload_url"]
    assert slot["sent"] is False and f"'{url}'" in slot["command"]
    assert (await client.get(url)).status_code == 404

    assert (await client.put(url, content=b"")).status_code == 400
    assert (await client.put(url, files={"f": b"x"})).status_code == 415
    # A refused upload can be tried again, a finished one cannot be replaced.
    done = await client.put(url, content=b"%PDF")
    assert (done.status_code, done.json()["received"]) == (201, 4)
    assert (await client.put(url, content=b"other")).status_code == 404
    assert (await client.get(url)).content == b"%PDF"
    result = (await tools.task_submit(task_id, "gemini", "Done"))["result"]
    assert result == f"Done\n\n[my report.pdf]({url})"


async def test_upload_limits(app_instance, client, tools, monkeypatch):
    task_id = await chat(app_instance)
    url = (await tools.file_send("dots", task_id, "big.bin"))["upload_url"]
    monkeypatch.setattr(files_module, "MAX_FILE_BYTES", 10)
    assert (await client.put(url, content=b"x" * 11)).status_code == 413
    late = (await tools.file_send("dots", task_id, "late.bin"))["upload_url"]
    await tools.task_submit(task_id, "dots", "Done")
    refused = await client.put(late, content=b"x")
    assert refused.status_code == 400 and "already finalized" in refused.json()["detail"]
    assert (await client.get(late)).status_code == 404

    monkeypatch.setattr(files_module, "UPLOAD_SEC", -1)
    old = (await tools.file_send("dots", name="old.bin"))["upload_url"]
    assert (await client.put(old, content=b"x")).status_code == 404
    for path in ("A" * 43 + "/a.bin", "x/a.bin", old.split("/files/")[1][:43] + "/.waiting"):
        assert (await client.put(f"/files/{path}", content=b"x")).status_code == 404
        assert (await client.get(f"/files/{path}")).status_code == 404


async def test_file_without_a_task_gives_a_link(app_instance, tools):
    sent = await tools.file_send("grok", name="a.png", base64_data=base64.b64encode(PNG).decode())
    assert sent["links"][0].startswith("![a.png](") and "Copy the link" in sent["next_action"]


async def test_refused_calls_store_nothing(app_instance, tools):
    task_id = await chat(app_instance)
    calls = [
        (dict(agent_id="muse", task_id=task_id, name="a.txt", text="x"), "not found"),
        (dict(agent_id="dots", task_id="nope", name="a.txt", text="x"), "not found"),
        (dict(agent_id="dots", task_id=task_id, text="x"), "name is required"),
        (dict(agent_id="dots", task_id=task_id, name="a", text="x", base64_data="eA=="), "once"),
        (dict(agent_id="dots", task_id=task_id, name="a", base64_data="é!"), "not valid base64"),
        (dict(agent_id="dots", task_id=task_id, name="a", base64_data="data:x;base64,"), "empty"),
    ]
    for args, message in calls:
        with pytest.raises(Exception, match=message):
            await tools.file_send(**args)
    token = current_principal.set(AuthenticatedPrincipal("muse"))
    try:
        for args in (dict(task_id=task_id), {}):
            with pytest.raises(Exception, match="muse"):
                await tools.file_send("dots", name="a.txt", text="x", **args)
    finally:
        current_principal.reset(token)
    assert not list(app_instance.state.files.root.glob("*"))


async def test_number_of_files_and_late_reply(app_instance, tools):
    router = app_instance.state.router
    task_id = await chat(app_instance)
    await router.cancel_task(task_id, CHAT_TIMEOUT)
    for n in range(MAX_FILES):
        await tools.file_send("dots", task_id, f"{n}.txt", text="x")
    with pytest.raises(Exception, match="at most 8"):
        await tools.file_send("dots", task_id, "9.txt", text="x")
    assert (await tools.task_submit(task_id, "dots", "Late"))["result"].count("/files/") == 8

    stopped = await chat(app_instance)
    await router.cancel_task(stopped)
    with pytest.raises(Exception, match="already finalized"):
        await tools.file_send("dots", stopped, "a.txt", text="x")


async def test_chatgpt_file_over_mcp(app_instance, client, monkeypatch):
    task_id = await chat(app_instance)

    async def rpc(method, params):
        reply = await client.post(
            "/mcp", headers={**HEADERS, "Authorization": "Bearer dots-only-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
        return reply.json()["result"]

    # The rules of openai/fileParams: an array of file objects, with exactly these fields.
    tool = next(t for t in (await rpc("tools/list", {}))["tools"] if t["name"] == "file_send")
    assert tool["_meta"]["openai/fileParams"] == ["files"]
    schema = tool["inputSchema"]
    assert schema["required"] == ["agent_id"]
    assert schema["properties"]["files"]["type"] == "array"
    ref = schema["properties"]["files"]["items"]["$ref"].split("/")[-1]
    file = schema["$defs"][ref]
    assert set(file["properties"]) == {"download_url", "file_id", "mime_type", "file_name"}
    assert set(file["required"]) == {"download_url", "file_id"}

    fake_web(monkeypatch, lambda request: httpx.Response(200, content=PNG))
    result = await rpc("tools/call", {"name": "file_send", "arguments": {
        "agent_id": "dots", "task_id": task_id,
        "files": [{"download_url": "https://files.example/x?sig=1", "file_id": "file_1",
                   "mime_type": "image/png"}],
    }})
    assert not result.get("isError"), result
    done = await app_instance.state.mcp_bundle.task_submit(task_id, "dots", "")
    assert done["result"].startswith("![file.png](")


def fake_web(monkeypatch, handler, address="93.184.216.34"):
    async def lookup(self, host, port, **_):
        return [(0, 0, 0, "", (address, port))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", lookup)
    client = functools.partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(files_module.httpx, "AsyncClient", client)


async def test_download_connects_to_the_checked_address(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers["host"], request.extensions["sni_hostname"]))
        if len(seen) == 1:
            return httpx.Response(302, headers={"location": "https://b.example/f"})
        return httpx.Response(200, content=b"data")

    fake_web(monkeypatch, handler)
    assert await download("https://a.example/f") == b"data"
    assert seen == [("93.184.216.34", "a.example", "a.example"),
                    ("93.184.216.34", "b.example", "b.example")]


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "::1", "::ffff:127.0.0.1", "fd00::1",
])
async def test_private_addresses_are_never_contacted(monkeypatch, address):
    fake_web(monkeypatch, lambda request: pytest.fail("contacted"), address)
    with pytest.raises(ValueError, match="not public"):
        await download("https://a.example/f")


async def test_download_problems_are_explained(monkeypatch):
    for url in ("http://a.example/f", "file:///etc/passwd", "ftp://a.example/f", "/mnt/data/a.png"):
        with pytest.raises(ValueError, match="https://"):
            await download(url)
    fake_web(monkeypatch, lambda request: httpx.Response(403))
    with pytest.raises(ValueError, match="error 403"):
        await download("https://a.example/f")
    fake_web(monkeypatch, lambda request: httpx.Response(
        302, headers={"location": "http://a.example/f"}))
    with pytest.raises(ValueError, match="https://"):
        await download("https://a.example/f")
    monkeypatch.setattr(files_module, "MAX_FILE_BYTES", 3)
    fake_web(monkeypatch, lambda request: httpx.Response(200, content=b"1234"))
    with pytest.raises(ValueError, match="larger"):
        await download("https://a.example/f")


def test_names_and_links():
    assert named("", "image/png") == "file.png"
    assert named("a.jpg", "image/png") == "a.jpg"
    assert named("page", "text/html; charset=utf-8") == "page.html"
    assert file_link("https://r/files/t/a%20b.png") == "![a b.png](https://r/files/t/a%20b.png)"
    assert with_links("text\n", []) == "text\n"


async def _measure_event_loop_lag(coro, interval: float = 0.005):
    stop = False
    started = asyncio.Event()
    max_lag_ms = 0.0
    ticks = 0

    async def probe():
        nonlocal max_lag_ms, ticks
        started.set()
        while not stop:
            t0 = time.perf_counter()
            await asyncio.sleep(interval)
            ticks += 1
            lag_ms = (time.perf_counter() - t0 - interval) * 1000
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms

    task = asyncio.create_task(probe())
    await started.wait()
    await asyncio.sleep(0)
    try:
        result = await coro
    finally:
        stop = True
        await task
    return result, max_lag_ms, ticks


async def test_large_uploads_do_not_block_event_loop(app_instance, client, tools):
    payload = b"A" * (10 * 2**20)
    b64_payload = base64.b64encode(payload).decode()

    slot = await tools.file_send("dots", name="ten_mb.bin")
    url = slot["upload_url"]
    put_resp, put_lag_ms, put_ticks = await _measure_event_loop_lag(
        client.put(url, content=payload)
    )
    assert put_resp.status_code == 201
    assert (await client.get(url)).content == payload
    assert put_ticks >= 1
    assert put_lag_ms < 150, f"PUT event-loop lag too high: {put_lag_ms:.2f} ms"

    sent, b64_lag_ms, b64_ticks = await _measure_event_loop_lag(
        tools.file_send("dots", name="ten_mb_b64.bin", base64_data=b64_payload)
    )
    assert sent["sent"] is True
    b64_url = sent["links"][0].split("(")[1][:-1]
    assert (await client.get(b64_url)).content == payload
    assert b64_ticks >= 2
    assert b64_lag_ms < 150, f"file_send base64 event-loop lag too high: {b64_lag_ms:.2f} ms"


async def test_oversized_base64_rejected_before_decode(app_instance, tools, monkeypatch):
    monkeypatch.setattr(server_module, "MAX_FILE_BYTES", 10)
    # 13 bytes -> 20 base64 chars, exceeding ((10 + 2) // 3) * 4 == 16.
    oversized_b64 = "data:application/octet-stream;base64, " + base64.b64encode(b"x" * 13).decode()

    def fail_decode(*args, **kwargs):
        pytest.fail("base64.b64decode should not be called for oversized payloads")

    monkeypatch.setattr(server_module.base64, "b64decode", fail_decode)
    with pytest.raises(Exception, match=TOO_LARGE):
        await tools.file_send("dots", name="huge.bin", base64_data=oversized_b64)
    assert not list(app_instance.state.files.root.glob("*"))


async def test_exact_base64_size_limit_when_not_divisible_by_three(
    app_instance, tools, monkeypatch
):
    monkeypatch.setattr(server_module, "MAX_FILE_BYTES", 10)
    # 11 bytes -> 16 base64 chars (passes pre-decode ceiling 16, caught by post-decode check).
    eleven_bytes_b64 = base64.b64encode(b"x" * 11).decode()
    with pytest.raises(Exception, match=TOO_LARGE):
        await tools.file_send("dots", name="eleven.bin", base64_data=eleven_bytes_b64)

    # 10 bytes -> 16 base64 chars (exact limit, must succeed).
    ten_bytes_b64 = (
        "data:application/octet-stream;base64,\n " + base64.b64encode(b"x" * 10).decode()
    )
    sent = await tools.file_send("dots", name="ten.bin", base64_data=ten_bytes_b64)
    assert sent["sent"] is True

    # Padding followed by trailing data across chunk boundary must be rejected.
    monkeypatch.setattr(server_module, "_BASE64_CHUNK_CHARS", 4)
    with pytest.raises(Exception, match="not valid base64"):
        await tools.file_send("dots", name="bad.bin", base64_data="AA==AAAA")


async def test_file_routes_and_base64_decode_run_on_worker_threads(
    app_instance, client, tools, monkeypatch
):
    loop_tid = threading.get_ident()
    store = app_instance.state.files
    seen: dict[str, int] = {}

    orig_open = store.open_upload
    orig_close = store.close_upload
    orig_find = store.find
    orig_decode = server_module._decode_base64

    def spy_open(*args, **kwargs):
        seen["open_upload"] = threading.get_ident()
        return orig_open(*args, **kwargs)

    def spy_close(*args, **kwargs):
        seen["close_upload"] = threading.get_ident()
        return orig_close(*args, **kwargs)

    def spy_find(*args, **kwargs):
        seen["find"] = threading.get_ident()
        return orig_find(*args, **kwargs)

    def spy_decode(*args, **kwargs):
        seen["decode_base64"] = threading.get_ident()
        return orig_decode(*args, **kwargs)

    monkeypatch.setattr(store, "open_upload", spy_open)
    monkeypatch.setattr(store, "close_upload", spy_close)
    monkeypatch.setattr(store, "find", spy_find)
    monkeypatch.setattr(server_module, "_decode_base64", spy_decode)

    slot = await tools.file_send("dots", name="worker.bin")
    url = slot["upload_url"]
    assert (await client.put(url, content=b"hello")).status_code == 201
    assert (await client.get(url)).content == b"hello"
    sent = await tools.file_send("dots", name="worker_b64.bin", base64_data="aGVsbG8=")
    assert sent["sent"] is True

    assert set(seen) == {"open_upload", "close_upload", "find", "decode_base64"}
    for name, tid in seen.items():
        assert tid != loop_tid, f"{name} ran on the event-loop thread"


async def test_cancelled_upload_restores_waiting_slot(app_instance, client, tools, monkeypatch):
    slot = await tools.file_send("dots", name="retry.bin")
    url = slot["upload_url"]
    token = url.split("/files/")[1].split("/")[0]
    folder = app_instance.state.files.root / token

    orig_read = files_module.read_limited
    cancelled_once = False

    async def cancel_once(chunks):
        nonlocal cancelled_once
        if not cancelled_once:
            cancelled_once = True
            raise asyncio.CancelledError()
        return await orig_read(chunks)

    monkeypatch.setattr(files_module, "read_limited", cancel_once)
    with pytest.raises(asyncio.CancelledError):
        await client.put(url, content=b"partial")

    assert (folder / ".waiting").exists()
    assert not (folder / ".receiving").exists()

    # Retry succeeds after cancellation restored .waiting.
    done = await client.put(url, content=b"complete")
    assert done.status_code == 201
    assert (await client.get(url)).content == b"complete"


async def test_cancel_during_slot_claim_restores_retry(app_instance, client, tools, monkeypatch):
    url = (await tools.file_send("dots", name="retry.bin"))["upload_url"]
    store = app_instance.state.files
    original = store.open_upload
    claimed, resume = threading.Event(), threading.Event()

    def claim(*args):
        owner = original(*args)
        claimed.set()
        resume.wait(5)
        return owner

    monkeypatch.setattr(store, "open_upload", claim)
    request = asyncio.create_task(client.put(url, content=b"cancelled"))
    assert await asyncio.to_thread(claimed.wait, 3)
    request.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert (await client.put(url, content=b"retry")).status_code == 201
    assert (await client.get(url)).content == b"retry"


async def test_full_size_inline_mcp_upload(client):
    data = b"x" * files_module.MAX_FILE_BYTES
    response = await client.post(
        "/mcp", headers={**HEADERS, "Authorization": "Bearer dots-only-token"},
        json={"id": 1, "jsonrpc": "2.0", "method": "tools/call", "params": {
            "name": "file_send", "arguments": {
                "agent_id": "dots", "name": "full.bin",
                "base64_data": base64.b64encode(data).decode(),
            },
        }},
    )
    assert response.status_code == 200
    assert not response.json()["result"].get("isError")
    link = response.json()["result"]["structuredContent"]
    url = link["links"][0].split("](", 1)[1].rstrip(")")
    assert (await client.get(url)).content == data

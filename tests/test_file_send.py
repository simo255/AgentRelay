"""Files that any agent sends with the file_send tool."""

import base64
import functools

import httpx
import pytest
from test_files import PNG

from agentRelay import files as files_module
from agentRelay.auth import AuthenticatedPrincipal, current_principal
from agentRelay.core.router import CHAT_TIMEOUT
from agentRelay.files import MAX_FILES, download, file_link, named, with_links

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

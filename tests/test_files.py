import asyncio
import base64
import json
import os
from unittest.mock import AsyncMock

import pytest
from test_muse_direct import direct, process, send  # noqa: F401

from agentRelay.bridges.muse_direct import with_files

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 50


def line(**data):
    return json.dumps(data).encode()


async def run(worker, *lines):
    worker._open = AsyncMock(return_value=process(b'{"ready":true}', *lines))
    task = await send(worker)
    await asyncio.gather(*worker.jobs.values())
    return await worker.router.repository.get_task(task.id)


async def test_image_without_text_reaches_the_chat(direct, client):  # noqa: F811
    half = [base64.b64encode(part).decode() for part in (PNG[:30], PNG[30:])]
    task = await run(
        direct, line(answer="", files=1), line(file=0, name="cat.png", image=True, size=len(PNG)),
        line(data=half[0]), line(data=half[1]),
    )
    assert task.status == "completed"
    assert task.result.startswith("![cat.png](http://testserver/files/")
    reply = await client.get(task.result[len("![cat.png]("):-1])
    assert reply.content == PNG
    assert reply.headers["content-type"] == "image/png"
    assert reply.headers["content-disposition"].startswith("inline")


async def test_lost_file_keeps_the_answer(direct):  # noqa: F811
    task = await run(
        direct, line(answer="Here: [r](muse-file:0)", files=2),
        line(file=0, name="r.pdf", error=True), line(file=1, name="b.pdf", size=9), b"",
    )
    assert task.status == "completed"
    assert task.result == (
        "Here: (r: not received, open Muse to see it)\n\n"
        "(b.pdf: not received, open Muse to see it)"
    )


async def test_empty_answer_is_still_an_error(direct):  # noqa: F811
    direct._recover = AsyncMock(return_value=None)
    assert (await run(direct, line(answer=" ", files=0))).status == "failed"


async def test_recovered_reply_keeps_its_files(direct):  # noqa: F811
    proc = process(
        line(answer="Done", files=1), line(file=0, name="a.txt", size=2), line(data="aGk="))
    direct._launch = AsyncMock(return_value=proc)
    answer = await direct._recover({"startedAt": 1, "sessionId": "s"})
    assert answer.startswith("Done\n\n[a.txt](http://testserver/files/")


def test_links_replace_mentions_and_the_rest_goes_last():
    files = [{"name": "a.png", "image": True, "url": "https://r/a"},
             {"name": "b.pdf", "image": False, "url": "https://r/b"}]
    assert with_files("See ![A](muse-file:0).", files) == (
        "See ![A](https://r/a).\n\n[b.pdf](https://r/b)")
    assert with_files("[w](https://r/b)", files[1:]) == "[w](https://r/b)"


@pytest.mark.parametrize("name", ["page.html", "draw.svg", "r.pdf"])
async def test_other_files_are_only_downloaded(app_instance, client, name):
    reply = await client.get(app_instance.state.files.save(name, b"<script>"))
    assert reply.headers["content-type"] == "application/octet-stream"
    assert reply.headers["content-disposition"].startswith("attachment")
    assert "sandbox" in reply.headers["content-security-policy"]


async def test_links_cannot_be_guessed_or_escape(app_instance, client):
    store = app_instance.state.files
    url = store.save("../../é (1).png", PNG)
    assert (await client.get(url)).content == PNG
    token = url.split("/files/")[1].split("/")[0]
    for path in ("A" * 43 + "/a.png", f"{token}/..", f"{token}/%2E%2E%2Fx", f"{token}/..%5Cx",
                 f"{token}/", token, "../x"):
        assert (await client.get(f"/files/{path}")).status_code == 404


def test_old_files_are_deleted(app_instance):
    store = app_instance.state.files
    store.save("old.png", PNG)
    os.utime(next(store.root.iterdir()), (1, 1))
    new = store.save("new.png", PNG)
    assert store.purge(90) == 1
    assert [f.name for f in store.root.iterdir()] == [new.split("/")[-2]]

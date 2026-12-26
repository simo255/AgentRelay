"""Inbound ACP attachments: API upload, extraction, formatting, and gateway delivery."""

from __future__ import annotations

import asyncio
import base64
import io
import zipfile
from pathlib import Path
from typing import Any

import httpx

from agentRelay.acp.attachments import (
    MAX_INLINE_CHARS,
    extract_attachments,
    extract_text,
    format_attachments,
)
from agentRelay.acp.gateway import ACPGateway
from agentRelay.acp.sessions import ACPSessionStore

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _make_docx(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body = "".join(
        f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml.encode("utf-8"))
    return buf.getvalue()


async def test_upload_inbound_file_admin_only(client: httpx.AsyncClient, app_instance) -> None:
    import json
    import time

    denied = await client.post(
        "/api/files",
        params={"name": "note.txt"},
        content=b"hello",
        headers={"Authorization": "Bearer dots-only-token", "Content-Type": "text/plain"},
    )
    assert denied.status_code == 403

    empty = await client.post(
        "/api/files",
        params={"name": "empty.txt"},
        content=b"",
        headers={"Authorization": "Bearer test-secret-token", "Content-Type": "text/plain"},
    )
    assert empty.status_code == 400

    ok = await client.post(
        "/api/files",
        params={"name": "shot"},
        content=PNG_1X1,
        headers={"Authorization": "Bearer test-secret-token", "Content-Type": "image/png"},
    )
    assert ok.status_code == 201
    payload = ok.json()
    assert payload["name"] == "shot.png"
    assert payload["size"] == len(PNG_1X1)
    assert payload["expires_in_sec"] == 600
    assert payload["max_reads"] == 3
    assert payload["link"].startswith("![shot.png](")

    # Reads succeed up to max_reads (3), then return 404 and delete the folder.
    for _ in range(3):
        fetched = await client.get(payload["url"])
        assert fetched.status_code == 200 and fetched.content == PNG_1X1
        assert fetched.headers.get("cache-control") == "no-store"
    exhausted = await client.get(payload["url"])
    assert exhausted.status_code == 404
    token = payload["url"].rsplit("/", 2)[-2]
    assert not (app_instance.state.files.root / token).exists()

    # Expired inbound file returns 404 and is deleted.
    exp = await client.post(
        "/api/files",
        params={"name": "old.png"},
        content=PNG_1X1,
        headers={"Authorization": "Bearer test-secret-token", "Content-Type": "image/png"},
    )
    assert exp.status_code == 201
    exp_url = exp.json()["url"]
    exp_token = exp_url.rsplit("/", 2)[-2]
    meta_path = app_instance.state.files.root / exp_token / ".meta"
    meta_path.write_text(
        json.dumps({"expires": time.time() - 5, "reads_left": 3}), encoding="utf-8"
    )
    assert (await client.get(exp_url)).status_code == 404
    assert not (app_instance.state.files.root / exp_token).exists()


async def test_extract_and_format_all_attachment_types(tmp_path: Path) -> None:
    local_file = tmp_path / "notes.md"
    local_file.write_text("# Hello\nWorld", encoding="utf-8")
    docx_bytes = _make_docx(["First paragraph", "Second paragraph"])
    pdf_bytes = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\nfake"

    prompt = [
        {"type": "image", "mimeType": "image/png", "data": base64.b64encode(PNG_1X1).decode()},
        {
            "type": "resource",
            "resource": {
                "uri": "file:///data/prices.csv",
                "mimeType": "text/csv",
                "text": "item,price\napple,2\n",
            },
        },
        {
            "type": "resource",
            "resource": {
                "uri": "file:///docs/report.docx",
                "mimeType": (
                    "application/vnd.openxmlformats-officedocument"
                    ".wordprocessingml.document"
                ),
                "blob": base64.b64encode(docx_bytes).decode(),
            },
        },
        {
            "type": "resource",
            "resource": {
                "uri": "file:///docs/doc.pdf",
                "mimeType": "application/pdf",
                "blob": base64.b64encode(pdf_bytes).decode(),
            },
        },
        {
            "type": "resource_link",
            "uri": local_file.as_uri(),
            "name": "notes.md",
            "mimeType": "text/markdown",
        },
    ]

    attachments = extract_attachments(prompt)
    assert len(attachments) == 5
    assert extract_text(attachments[2]) == "First paragraph\nSecond paragraph"
    assert extract_text(attachments[3]) is None

    uploaded_names: list[str] = []

    async def fake_upload(name: str, mime: str, data: bytes) -> dict[str, Any]:
        uploaded_names.append(name)
        is_img = mime.startswith("image/")
        prefix = "!" if is_img else ""
        return {"url": f"https://relay.test/{name}", "link": f"{prefix}[{name}](https://relay.test/{name})"}

    formatted = await format_attachments(attachments, fake_upload)
    # Only binaries are uploaded; inline text/DOCX never create a URL.
    assert uploaded_names == ["image.png", "doc.pdf"]
    assert "Attached image: ![image.png](https://relay.test/image.png)" in formatted
    assert "Attached file: prices.csv" in formatted
    assert "item,price" in formatted
    assert "First paragraph\nSecond paragraph" in formatted
    assert "Attached file: [doc.pdf](https://relay.test/doc.pdf)" in formatted
    assert "%PDF" not in formatted
    assert "# Hello\nWorld" in formatted


async def test_large_text_attachment_is_truncated() -> None:
    big_text = "A" * (MAX_INLINE_CHARS + 500)
    attachments = extract_attachments([
        {
            "type": "resource",
            "resource": {"name": "big.txt", "mimeType": "text/plain", "text": big_text},
        }
    ])

    async def fake_upload(name: str, _mime: str, _data: bytes) -> dict[str, Any]:
        return {"url": f"https://relay.test/{name}", "link": f"[{name}](https://relay.test/{name})"}

    formatted = await format_attachments(attachments, fake_upload)
    assert "...[truncated]" in formatted
    assert len(formatted) < MAX_INLINE_CHARS + 200


async def test_gateway_capabilities_and_inbound_attachments(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.gemini_bridge import GeminiDirect

    router = app_instance.state.router
    direct = router.gemini_direct = GeminiDirect(router, str(tmp_path / "session.json"))
    direct.session_path.write_text("{}", encoding="utf-8")
    router.bridges["gemini"].direct = direct

    received: list[tuple[str, str | None, list[tuple[str, str, bytes]] | None]] = []

    def fake_deliver(
        prompt: str,
        thread_key: str | None = None,
        attachments: list[tuple[str, str, bytes]] | None = None,
    ) -> str:
        received.append((prompt, thread_key, attachments))
        return "Got it"

    direct.files = app_instance.state.files
    direct._deliver = fake_deliver
    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    gw = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="gemini",
        timeout_sec=30,
        session_store=ACPSessionStore(tmp_path / "acp.json"),
        write_line=writer,
    )

    await gw.handle_message({"id": 1, "method": "initialize", "params": {}}, client)
    caps = sent[-1]["result"]["agentCapabilities"]["promptCapabilities"]
    assert caps["image"] is True
    assert caps["embeddedContext"] is True

    await gw.handle_message({"id": 2, "method": "session/new", "params": {}}, client)
    sid = sent[-1]["result"]["sessionId"]

    # Image-only turn (no text block)
    await gw.handle_message(
        {
            "id": 3,
            "method": "session/prompt",
            "params": {
                "sessionId": sid,
                "prompt": [
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": base64.b64encode(PNG_1X1).decode(),
                    }
                ],
            },
        },
        client,
    )
    await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)
    assert "Attached image: image.png (sent natively)" in received[0][0]
    assert "/files/" not in received[0][0]
    assert received[0][1] == f"acp:{sid}"
    assert received[0][2] == [("image.png", "image/png", PNG_1X1)]

    # Text + embedded CSV resource
    await gw.handle_message(
        {
            "id": 4,
            "method": "session/prompt",
            "params": {
                "sessionId": sid,
                "prompt": [
                    {"type": "text", "text": "Summarize this CSV"},
                    {
                        "type": "resource",
                        "resource": {
                            "uri": "file:///tmp/data.csv",
                            "mimeType": "text/csv",
                            "text": "col\n42\n",
                        },
                    },
                ],
            },
        },
        client,
    )
    await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)
    assert "Summarize this CSV" in received[1][0]
    assert "col\n42" in received[1][0]

    # /new + image resets thread and immediately sends the image in :g1
    await gw.handle_message(
        {
            "id": 5,
            "method": "session/prompt",
            "params": {
                "sessionId": sid,
                "prompt": [
                    {"type": "text", "text": "/new"},
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": base64.b64encode(PNG_1X1).decode(),
                    },
                ],
            },
        },
        client,
    )
    await asyncio.gather(*gw._inflight_prompts.values(), return_exceptions=True)
    assert "Attached image: image.png (sent natively)" in received[2][0]
    assert "/files/" not in received[2][0]
    assert received[2][1] == f"acp:{sid}:g1"
    assert received[2][2] == [("image.png", "image/png", PNG_1X1)]


def test_gemini_scotty_upload_and_send_attachments() -> None:
    import json

    from agentRelay.bridges.gemini_transport import ENDPOINT, Session, send

    calls: list[tuple[str, str, dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url), dict(request.headers), request.content))
        if request.url.path == "/upload/":
            return httpx.Response(
                200,
                headers={"x-goog-upload-url": "https://push.clients6.google.com/upload/session-1"},
            )
        if request.url.path == "/upload/session-1":
            return httpx.Response(
                200,
                headers={
                    "x-goog-upload-status": "final",
                    "x-goog-upload-header-blob-id": "/contrib_service/ttl_1d/test_blob",
                },
            )
        assert str(request.url) == ENDPOINT
        body = json.loads(request.content)
        atts = body["variables"]["input"]["request"]["query"]["attachments"]
        assert atts == [
            {
                "name": "dot.png",
                "blob": {
                    "blobId": "/contrib_service/ttl_1d/test_blob",
                    "mimeType": "image/png",
                },
            }
        ]
        return httpx.Response(
            200,
            json={
                "data": {
                    "generate": {
                        "phase": "COMPLETED",
                        "conversationId": "c_img",
                        "turn": {
                            "currentTurnIdentifiers": {
                                "conversationId": "c_img",
                                "requestId": "r1",
                            },
                            "response": {
                                "selectedResponseId": "rc1",
                                "modelResponses": [
                                    {"responseId": "rc1", "textResponse": {"text": "Red"}}
                                ],
                            },
                        },
                    }
                }
            },
        )

    session = Session(
        "xsrf",
        "ctx",
        "sig",
        upload_feed="feeds/mcudyrk2a4khkz",
        upload_pctx="pctx-val",
        upload_url="https://push.clients6.google.com/upload/",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        reply = send(
            client,
            session,
            "What color?",
            page_checked=True,
            attachments=[("dot.png", "image/png", PNG_1X1)],
        )
    assert reply.text == "Red"
    assert len(calls) == 3
    assert calls[0][2]["push-id"] == "feeds/mcudyrk2a4khkz"
    assert calls[0][2]["x-client-pctx"] == "pctx-val"
    assert calls[0][2]["x-tenant-id"] == "bard-storage"
    assert calls[1][3] == PNG_1X1


async def test_private_upload_mcp_file_read_and_never_public(
    client: httpx.AsyncClient, app_instance
) -> None:
    from agentRelay.auth import AuthenticatedPrincipal
    from agentRelay.mcp_server.server import current_principal

    resp = await client.post(
        "/api/files",
        params={"name": "secret.png", "private": "true"},
        content=PNG_1X1,
        headers={"Authorization": "Bearer test-secret-token", "Content-Type": "image/png"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert "url" not in data and "link" not in data
    file_id = data["file_id"]

    # Private files are never served on GET /files/...
    assert (await client.get(f"/files/{file_id}/secret.png")).status_code == 404
    assert (await client.get(f"/files/_private/{file_id}/secret.png")).status_code == 404

    bundle = app_instance.state.mcp_bundle
    token = current_principal.set(
        AuthenticatedPrincipal(agent_id="dots", is_admin=False)
    )
    try:
        read = await bundle.file_read(file_id=file_id, agent_id="dots")
        assert read["name"] == "secret.png"
        assert read["mime_type"] == "image/png"
        assert read["size"] == len(PNG_1X1)
        assert base64.b64decode(read["base64_data"]) == PNG_1X1

        from mcp.server.mcpserver.exceptions import ToolError

        try:
            await bundle.file_read(file_id=file_id, agent_id="muse")
        except ToolError as exc:
            assert "belongs to 'dots'" in str(exc)
        else:
            raise AssertionError("Expected ToolError for mismatched agent_id")
    finally:
        current_principal.reset(token)


async def test_dots_and_muse_use_zero_url_private_attachments(
    client: httpx.AsyncClient, app_instance, tmp_path: Path
) -> None:
    from agentRelay.bridges.muse_direct import MuseDirect

    sent: list[dict[str, Any]] = []

    async def writer(obj: dict[str, Any]) -> None:
        sent.append(obj)

    # Dots: private upload + file_read instruction, zero public URL
    gw_dots = ACPGateway(
        base_url="http://testserver",
        token="test-secret-token",
        default_target="dots",
        timeout_sec=10,
        session_store=ACPSessionStore(tmp_path / "dots_acp.json"),
        write_line=writer,
    )
    await gw_dots.handle_message({"id": 1, "method": "session/new", "params": {}}, client)
    sid_dots = sent[-1]["result"]["sessionId"]
    await gw_dots.handle_message(
        {
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": sid_dots,
                "prompt": [
                    {"type": "text", "text": "Inspect this"},
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": base64.b64encode(PNG_1X1).decode(),
                    },
                ],
            },
        },
        client,
    )
    dots_tasks = await app_instance.state.router.repository.list_tasks(agent_id="dots")
    for _ in range(20):
        if dots_tasks:
            break
        await asyncio.sleep(0.05)
        dots_tasks = await app_instance.state.router.repository.list_tasks(agent_id="dots")
    assert dots_tasks
    dots_task = dots_tasks[0]
    assert "/files/" not in dots_task.instructions
    assert 'file_read(file_id="' in dots_task.instructions
    assert any(r.startswith("file:") for r in dots_task.context_refs)
    for task in list(gw_dots._inflight_prompts.values()):
        task.cancel()
    await asyncio.gather(*gw_dots._inflight_prompts.values(), return_exceptions=True)

    # Muse: private upload + native MuseChatItem loaded by MuseDirect._load_items
    fid = app_instance.state.files.save_private("photo.png", PNG_1X1, "image/png")
    task, _ = await app_instance.state.router.assign_task(
        from_agent="mausbot",
        to_agent="muse",
        title="Photo",
        instructions="What is this?",
        wake_target=False,
        notify_origin=False,
        attachment_ids=[fid],
    )
    direct = MuseDirect(app_instance.state.router, None, "/unused", app_instance.state.files)
    items = direct._load_items(task)
    assert items == [{
        "type": "image",
        "mime_type": "image/png",
        "data_base64": base64.b64encode(PNG_1X1).decode("ascii"),
        "filename": "photo.png",
    }]
    direct._delete_items(task)
    assert app_instance.state.files.read_private(fid) is None

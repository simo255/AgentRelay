"""Inbound attachment parsing, text extraction, and prompt formatting for ACP."""

from __future__ import annotations

import base64
import binascii
import io
import mimetypes
import re
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname
from xml.etree import ElementTree

# Keep the ACP gateway free of server-only dependencies (fastapi, pydantic, sqlalchemy).
MAX_FILE_BYTES = 20 * 2**20
MAX_FILES = 8
IMAGES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
MAX_INLINE_CHARS = 24_000
MAX_TOTAL_INLINE_CHARS = 48_000
MAX_DOCX_XML_BYTES = 10 * 1024 * 1024
_MAX_B64_CHARS = (MAX_FILE_BYTES * 4 // 3) + 1024


def safe_name(name: str) -> str:
    """Keep a short name that works in a path and in a Markdown link."""
    return re.sub(r"[^\w.\- ]", "_", name)[-60:].strip(" .") or "file"


def named(name: str, mime_type: str) -> str:
    """Add the missing extension, which decides whether a chat shows an image."""
    if Path(name).suffix:
        return name
    return (name or "file") + (mimetypes.guess_extension(mime_type.split(";")[0].strip()) or "")

_TEXT_EXTENSIONS = frozenset({
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".xml",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".log", ".html", ".htm",
    ".css", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".py", ".sh", ".bash",
    ".ps1", ".sql", ".java", ".go", ".rs", ".c", ".h", ".cpp", ".hpp", ".rb", ".php",
})
_TEXT_MIMES = frozenset({
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
    "application/toml",
    "application/sql",
    "application/csv",
})


@dataclass(slots=True)
class Attachment:
    """A single inbound file or image extracted from an ACP session/prompt payload."""

    name: str
    mime_type: str = ""
    data: bytes | None = None
    text: str | None = None
    uri: str = ""


def _decode_base64(raw_b64: str) -> bytes | None:
    compact = "".join(raw_b64.split())
    if not compact or len(compact) > _MAX_B64_CHARS:
        return None
    try:
        data = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(data) > MAX_FILE_BYTES:
        return None
    return data


def _name_from_uri(uri: str, fallback: str) -> str:
    if not uri:
        return fallback
    path = unquote(urlsplit(uri).path)
    base = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].strip()
    return base or fallback


def _extract_docx_text(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_BYTES:
                return None
            xml_bytes = archive.read(info)
        root = ElementTree.fromstring(xml_bytes)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, OSError):
        return None

    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith("}p") or elem.tag == "p":
            parts = [
                child.text
                for child in elem.iter()
                if (child.tag.endswith("}t") or child.tag == "t") and child.text
            ]
            line = "".join(parts).strip()
            if line:
                paragraphs.append(line)
    return "\n".join(paragraphs) if paragraphs else None


def extract_attachments(prompt: Any) -> list[Attachment]:
    """Parse image, resource, and resource_link blocks from an ACP prompt list."""
    if not isinstance(prompt, list):
        return []

    found: list[Attachment] = []
    for block in prompt:
        if len(found) >= MAX_FILES:
            break
        if not isinstance(block, dict):
            continue
        btype = block.get("type")

        if btype == "image":
            b64 = block.get("data")
            if not isinstance(b64, str):
                continue
            raw = _decode_base64(b64)
            if raw is None:
                continue
            mime = str(block.get("mimeType") or "image/png").split(";")[0].strip().lower()
            uri = str(block.get("uri") or "")
            raw_name = str(block.get("name") or _name_from_uri(uri, "image"))
            found.append(
                Attachment(
                    name=safe_name(named(raw_name, mime)),
                    mime_type=mime,
                    data=raw,
                    uri=uri,
                )
            )

        elif btype == "resource":
            res = block.get("resource")
            if not isinstance(res, dict):
                continue
            uri = str(res.get("uri") or "")
            mime = str(res.get("mimeType") or "").split(";")[0].strip().lower()
            raw_name = str(res.get("name") or _name_from_uri(uri, "file"))
            if isinstance(res.get("text"), str):
                encoded = res["text"].encode("utf-8")
                if len(encoded) > MAX_FILE_BYTES:
                    continue
                name = safe_name(named(raw_name, mime or "text/plain"))
                found.append(
                    Attachment(
                        name=name,
                        mime_type=mime or "text/plain",
                        data=encoded,
                        text=res["text"],
                        uri=uri,
                    )
                )
            elif isinstance(res.get("blob"), str):
                raw = _decode_base64(res["blob"])
                if raw is None:
                    continue
                name = safe_name(named(raw_name, mime))
                found.append(Attachment(name=name, mime_type=mime, data=raw, uri=uri))

        elif btype == "resource_link":
            uri = str(block.get("uri") or "")
            if not uri:
                continue
            mime = str(block.get("mimeType") or "").split(";")[0].strip().lower()
            raw_name = str(block.get("name") or _name_from_uri(uri, "file"))
            name = safe_name(named(raw_name, mime))
            if uri.startswith("file://"):
                parsed = urlsplit(uri)
                local_path = Path(url2pathname(unquote(parsed.path)))
                try:
                    if (
                        local_path.is_file()
                        and not local_path.is_symlink()
                        and local_path.stat().st_size <= MAX_FILE_BYTES
                    ):
                        raw = local_path.read_bytes()
                        found.append(
                            Attachment(name=name, mime_type=mime, data=raw, uri=uri)
                        )
                    else:
                        found.append(Attachment(name=name, mime_type=mime, data=None, uri=uri))
                except OSError:
                    found.append(Attachment(name=name, mime_type=mime, data=None, uri=uri))
            elif uri.startswith(("http://", "https://")):
                found.append(Attachment(name=name, mime_type=mime, data=None, uri=uri))

    return found


def extract_text(att: Attachment) -> str | None:
    """Return readable text for text-like files and DOCX documents, or None for binaries."""
    if att.text is not None:
        return att.text
    if att.data is None:
        return None
    suffix = Path(att.name).suffix.lower()
    mime = att.mime_type.lower()
    if suffix == ".docx" or "wordprocessingml.document" in mime:
        return _extract_docx_text(att.data)
    if mime.startswith("text/") or mime in _TEXT_MIMES or suffix in _TEXT_EXTENSIONS:
        if b"\x00" in att.data[:4096]:
            return None
        return att.data.decode("utf-8", errors="replace").replace("\r\n", "\n")
    return None


async def format_attachments(
    attachments: list[Attachment],
    upload: Callable[[str, str, bytes], Awaitable[dict[str, Any] | None]],
    *,
    target_agent: str = "",
    private_ids: list[str] | None = None,
) -> str:
    """Format inbound attachments, avoiding URLs for inline text and private uploads."""
    remaining = MAX_TOTAL_INLINE_CHARS
    parts: list[str] = []

    for att in attachments:
        text = extract_text(att)
        inline_text = text is not None and bool(text.strip()) and remaining > 0
        limit = min(MAX_INLINE_CHARS, remaining) if inline_text else 0
        truncated = inline_text and text is not None and len(text) > limit

        # Never upload full text/DOCX attachments that fit inline: no URL is created.
        uploaded: dict[str, Any] | None = None
        if att.data and (not inline_text or truncated):
            try:
                uploaded = await upload(att.name, att.mime_type, att.data)
            except Exception:
                uploaded = None

        file_id = str(uploaded["file_id"]) if uploaded and uploaded.get("file_id") else ""
        if file_id and private_ids is not None:
            private_ids.append(file_id)
        link = str(uploaded["link"]) if uploaded and uploaded.get("link") else ""
        is_image = (
            att.mime_type.startswith("image/")
            or Path(att.name).suffix.lower() in IMAGES
        )
        label = "Attached image" if is_image else "Attached file"

        if inline_text and text is not None:
            if truncated:
                snippet = text[:limit].rstrip() + "\n...[truncated]"
            else:
                snippet = text
            remaining -= min(len(text), limit)
            fence = "````" if "```" in snippet else "```"
            if link:
                header = f"Attached file: {link}"
            elif file_id and target_agent in {"muse", "gemini"}:
                header = f"Attached file: {att.name} (full file sent natively)"
            elif file_id:
                header = (
                    f"Attached file: {att.name} "
                    f'(call MCP tool file_read(file_id="{file_id}", agent_id="{target_agent}") '
                    "for the full file)"
                )
            else:
                header = f"Attached file: {att.name}"
            parts.append(f"{header}\n{fence}\n{snippet}\n{fence}")
        elif file_id and target_agent in {"muse", "gemini"}:
            parts.append(f"{label}: {att.name} (sent natively)")
        elif file_id:
            size = len(att.data) if att.data is not None else 0
            mime = att.mime_type or "application/octet-stream"
            parts.append(
                f"{label}: {att.name} ({mime}, {size} bytes) — "
                f'call MCP tool file_read(file_id="{file_id}", agent_id="{target_agent}") '
                "to read it."
            )
        elif link:
            parts.append(f"{label}: {link}")
        elif att.uri.startswith(("http://", "https://")):
            parts.append(f"Attached link: [{att.name}]({att.uri})")
        else:
            parts.append(f"Attached file: {att.name} (unavailable)")

    return "\n\n".join(parts)

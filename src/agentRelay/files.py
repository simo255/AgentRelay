"""Files that agents attach to a reply, served through links that cannot be guessed."""

import asyncio
import ipaddress
import json
import mimetypes
import re
import secrets
import shutil
import socket
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

MAX_FILE_BYTES = 20 * 2**20
TOO_LARGE = f"The file is larger than {MAX_FILE_BYTES // 2**20} MB"
MAX_FILES = 8
UPLOAD_SEC = 3600
INBOUND_TTL_SEC = 600
INBOUND_MAX_READS = 3
DOWNLOAD_SEC = 60
MAX_REDIRECTS = 3
# None of these are names that safe_name() returns, so they can never be read through a link.
_WAITING, _RECEIVING, _META, _PRIVATE = ".waiting", ".receiving", ".meta", "_private"

# Shown in the page. Everything else is downloaded, so a file can never run as a web page.
IMAGES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}


def safe_name(name: str) -> str:
    """Keep a short name that works in a path and in a Markdown link."""
    return re.sub(r"[^\w.\- ]", "_", name)[-60:].strip(" .") or "file"


def named(name: str, mime_type: str) -> str:
    """Add the missing extension, which decides whether a chat shows an image."""
    if Path(name).suffix:
        return name
    return (name or "file") + (mimetypes.guess_extension(mime_type.split(";")[0].strip()) or "")


def file_link(url: str) -> str:
    """Return the Markdown of a stored file. Chat apps show the images."""
    name = httpx.URL(url).path.rsplit("/", 1)[-1]
    return f"{'!' if Path(name).suffix.lower() in IMAGES else ''}[{name}]({url})"


def with_links(text: str, urls: list[str]) -> str:
    """Add the files that the text does not show yet."""
    rest = [file_link(url) for url in urls if url not in text]
    return "\n\n".join(part for part in (text.strip(), *rest) if part) if rest else text


async def _public_address(host: str, port: int) -> str:
    """Resolve a host, and refuse the server itself and its private network."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        raise ValueError("The file address cannot be reached") from None
    addresses = [ip[4][0] for ip in found]
    if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
        raise ValueError("The file address is not public")
    return addresses[0]


async def download(url: str) -> bytes:
    """Fetch a file from an address given by an agent, so only from the public internet."""
    try:
        async with (
            asyncio.timeout(DOWNLOAD_SEC),
            httpx.AsyncClient(timeout=30, trust_env=False) as client,
        ):
            for _ in range(MAX_REDIRECTS + 1):
                target = httpx.URL(url)
                if target.scheme != "https" or not target.host:
                    raise ValueError("The file address must start with https://")
                host = target.raw_host.decode()
                # Connect to the address that was checked: the name could change in between.
                address = await _public_address(host.strip("[]"), target.port or 443)
                async with client.stream(
                    "GET", target.copy_with(host=address),
                    headers={"Host": target.netloc.decode(), "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": host},
                ) as response:
                    if response.is_redirect:
                        url = str(target.join(response.headers.get("location", "")))
                        continue
                    if response.status_code != 200:
                        raise ValueError(
                            f"The file address answered with error {response.status_code}"
                        )
                    return await read_limited(response.aiter_bytes())
            raise ValueError("The file address redirects too many times")
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
        raise ValueError("The file could not be downloaded") from None


async def read_limited(chunks) -> bytes:
    data = bytearray()
    async for chunk in chunks:
        data += chunk
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(TOO_LARGE)
    return bytes(data)


class FileStore:
    def __init__(self, root: str, base_url: str):
        self.root = Path(root)
        self.base_url = base_url.rstrip("/")

    def save(
        self,
        name: str,
        data: bytes,
        *,
        ttl_sec: int | None = None,
        max_reads: int | None = None,
    ) -> str:
        """Store one file and return its public address."""
        path, url = self._new(name)
        path.write_bytes(data)
        if ttl_sec is not None or max_reads is not None:
            meta: dict[str, int | float] = {}
            if ttl_sec is not None:
                meta["expires"] = time.time() + ttl_sec
            if max_reads is not None:
                meta["reads_left"] = max_reads
            (path.parent / _META).write_text(json.dumps(meta), encoding="utf-8")
        return url

    def reserve(self, name: str, owner: dict[str, str]) -> str:
        """Return an address that accepts one upload, then serves the file."""
        path, url = self._new(name)
        note = {**owner, "expires": time.time() + UPLOAD_SEC}
        (path.parent / _WAITING).write_text(json.dumps(note), encoding="utf-8")
        return url

    def save_private(
        self,
        name: str,
        data: bytes,
        mime_type: str = "",
        *,
        ttl_sec: int = INBOUND_TTL_SEC,
    ) -> str:
        """Store an attachment privately (never served on GET /files/...), returning its ID."""
        safe = safe_name(name)
        file_id = secrets.token_urlsafe(32)
        folder = self.root / _PRIVATE / file_id
        folder.mkdir(parents=True, mode=0o700)
        (folder / safe).write_bytes(data)
        meta = {
            "name": safe,
            "mime_type": mime_type or "application/octet-stream",
            "expires": time.time() + ttl_sec,
        }
        (folder / _META).write_text(json.dumps(meta), encoding="utf-8")
        return file_id

    def read_private(self, file_id: str) -> tuple[str, str, bytes] | None:
        """Read a private attachment by ID, or None if missing or expired."""
        if not re.fullmatch(r"[\w-]{43}", file_id, re.ASCII):
            return None
        folder = self.root / _PRIVATE / file_id
        meta_path = folder / _META
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or time.time() > float(meta["expires"]):
                shutil.rmtree(folder, ignore_errors=True)
                return None
            safe = safe_name(str(meta["name"]))
            path = folder / safe
            if not path.is_file():
                shutil.rmtree(folder, ignore_errors=True)
                return None
            return safe, str(meta.get("mime_type") or "application/octet-stream"), path.read_bytes()
        except (OSError, ValueError, KeyError, TypeError):
            shutil.rmtree(folder, ignore_errors=True)
            return None

    def delete_private(self, file_id: str) -> None:
        """Remove a private attachment immediately after consumption."""
        if re.fullmatch(r"[\w-]{43}", file_id, re.ASCII):
            shutil.rmtree(self.root / _PRIVATE / file_id, ignore_errors=True)

    def _new(self, name: str) -> tuple[Path, str]:
        name = safe_name(name)
        token = secrets.token_urlsafe(32)
        folder = self.root / token
        folder.mkdir(parents=True, mode=0o700)
        return folder / name, self.url(token, name)

    def url(self, token: str, name: str) -> str:
        return f"{self.base_url}/files/{token}/{quote(name)}"

    def _path(self, token: str, name: str) -> Path | None:
        if not re.fullmatch(r"[\w-]{43}", token, re.ASCII) or safe_name(name) != name:
            return None
        return self.root / token / name

    def find(self, token: str, name: str) -> Path | None:
        path = self._path(token, name)
        return path if path and path.is_file() else None

    def open_read(
        self, token: str, name: str, *, consume: bool = True
    ) -> tuple[Path | None, bool]:
        """Return (path, is_ephemeral), enforcing TTL and read limits for inbound files."""
        path = self.find(token, name)
        if path is None:
            return None, False
        meta_path = path.parent / _META
        if not meta_path.is_file():
            return path, False
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            shutil.rmtree(path.parent, ignore_errors=True)
            return None, False
        if not isinstance(meta, dict):
            shutil.rmtree(path.parent, ignore_errors=True)
            return None, False
        if "expires" in meta and time.time() > float(meta["expires"]):
            shutil.rmtree(path.parent, ignore_errors=True)
            return None, False
        if "reads_left" in meta:
            left = int(meta["reads_left"])
            if left <= 0:
                shutil.rmtree(path.parent, ignore_errors=True)
                return None, False
            if consume:
                meta["reads_left"] = left - 1
                meta_path.write_text(json.dumps(meta), encoding="utf-8")
        return path, True

    def open_upload(self, token: str, name: str) -> dict[str, str] | None:
        """Return who reserved this address, or None. Only one upload at a time can hold it."""
        path = self._path(token, name)
        if path is None:
            return None
        try:
            (path.parent / _WAITING).rename(path.parent / _RECEIVING)
            owner = json.loads((path.parent / _RECEIVING).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return owner if owner["expires"] > time.time() else None

    def close_upload(self, token: str, name: str, data: bytes | None) -> None:
        """Keep the file, or let the agent try again when there is none."""
        path = self.root / token / name
        receiving = path.parent / _RECEIVING
        if data is None:
            receiving.rename(path.parent / _WAITING)
        else:
            path.write_bytes(data)
            receiving.unlink()

    def purge(self, older_than_days: int) -> int:
        """Delete files as old as the messages that are deleted, plus expired inbound files."""
        now = time.time()
        cutoff = now - older_than_days * 86400
        removed = 0
        for folder in self.root.glob("*"):
            if not folder.is_dir():
                continue
            if folder.name == _PRIVATE:
                for private_folder in folder.glob("*"):
                    if not private_folder.is_dir():
                        continue
                    meta_path = private_folder / _META
                    expired = private_folder.stat().st_mtime < cutoff
                    if not expired and meta_path.is_file():
                        try:
                            meta = json.loads(meta_path.read_text(encoding="utf-8"))
                            expired = (
                                not isinstance(meta, dict)
                                or ("expires" in meta and float(meta["expires"]) < now)
                            )
                        except (OSError, ValueError, TypeError):
                            expired = True
                    if expired:
                        shutil.rmtree(private_folder, ignore_errors=True)
                        removed += 1
                continue
            expired = folder.stat().st_mtime < cutoff
            meta_path = folder / _META
            if not expired and meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    expired = (
                        not isinstance(meta, dict)
                        or ("expires" in meta and float(meta["expires"]) < now)
                        or ("reads_left" in meta and int(meta["reads_left"]) <= 0)
                    )
                except (OSError, ValueError, TypeError):
                    expired = True
            if expired:
                shutil.rmtree(folder, ignore_errors=True)
                removed += 1
        return removed


router = APIRouter(include_in_schema=False)


@router.api_route("/files/{token}/{name}", methods=["GET", "HEAD"])
async def read_file(request: Request, token: str, name: str) -> FileResponse:
    path, ephemeral = await asyncio.to_thread(
        request.app.state.files.open_read, token, name, consume=request.method == "GET"
    )
    if path is None:
        raise HTTPException(status_code=404, detail="File not found")
    image = IMAGES.get(path.suffix.lower())
    return FileResponse(
        path,
        media_type=image or "application/octet-stream",
        filename=name,
        content_disposition_type="inline" if image else "attachment",
        headers={
            "Cache-Control": "no-store" if ephemeral else "private, max-age=86400",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Robots-Tag": "noindex",
        },
    )


@router.put("/files/{token}/{name}")
async def upload_file(request: Request, token: str, name: str) -> JSONResponse:
    """Receive a file at the address given by file_send. The address itself is the permission."""
    store, agents = request.app.state.files, request.app.state.router
    if request.headers.get("content-type", "").startswith("multipart/"):
        raise HTTPException(status_code=415, detail="Send the raw file, for example with curl -T")
    claim = asyncio.create_task(asyncio.to_thread(store.open_upload, token, name))
    try:
        owner = await asyncio.shield(claim)
    except asyncio.CancelledError:
        # The worker can still finish the rename after the request disconnects.
        if await claim is not None:
            await asyncio.shield(asyncio.to_thread(store.close_upload, token, name, None))
        raise
    if owner is None:
        raise HTTPException(status_code=404, detail="Unknown, used or expired upload address")
    data = None
    try:
        body = await read_limited(request.stream())
        if not body:
            raise ValueError("The file is empty")
        if owner["task_id"]:
            await agents.add_file(owner["task_id"], owner["agent_id"], store.url(token, name))
        data = body
    except ValueError as exc:
        raise HTTPException(
            status_code=413 if str(exc) == TOO_LARGE else 400, detail=str(exc)
        ) from None
    finally:
        await asyncio.shield(asyncio.to_thread(store.close_upload, token, name, data))
    return JSONResponse({"received": len(body), "link": file_link(store.url(token, name))}, 201)

"""Files that agents attach to a reply, served through links that cannot be guessed."""

import re
import secrets
import shutil
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

# Shown in the page. Everything else is downloaded, so a file can never run as a web page.
IMAGES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp",
}


def safe_name(name: str) -> str:
    """Keep a short name that works in a path and in a Markdown link."""
    return re.sub(r"[^\w.\- ]", "_", name)[-60:].strip(" .") or "file"


class FileStore:
    def __init__(self, root: str, base_url: str):
        self.root = Path(root)
        self.base_url = base_url.rstrip("/")

    def save(self, name: str, data: bytes) -> str:
        """Store one file and return its public address."""
        name = safe_name(name)
        token = secrets.token_urlsafe(32)
        folder = self.root / token
        folder.mkdir(parents=True, mode=0o700)
        (folder / name).write_bytes(data)
        return f"{self.base_url}/files/{token}/{quote(name)}"

    def find(self, token: str, name: str) -> Path | None:
        if not re.fullmatch(r"[\w-]{43}", token, re.ASCII) or safe_name(name) != name:
            return None
        path = self.root / token / name
        return path if path.is_file() else None

    def purge(self, older_than_days: int) -> int:
        """Delete files as old as the messages that are deleted."""
        cutoff = time.time() - older_than_days * 86400
        old = [f for f in self.root.glob("*") if f.is_dir() and f.stat().st_mtime < cutoff]
        for folder in old:
            shutil.rmtree(folder, ignore_errors=True)
        return len(old)


router = APIRouter(include_in_schema=False)


@router.api_route("/files/{token}/{name}", methods=["GET", "HEAD"])
async def read_file(request: Request, token: str, name: str) -> FileResponse:
    path = request.app.state.files.find(token, name)
    if path is None:
        raise HTTPException(status_code=404, detail="File not found")
    image = IMAGES.get(path.suffix.lower())
    return FileResponse(
        path,
        media_type=image or "application/octet-stream",
        filename=name,
        content_disposition_type="inline" if image else "attachment",
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Robots-Tag": "noindex",
        },
    )

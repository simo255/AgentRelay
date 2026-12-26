"""Dashboard UI routes and Server-Sent Events (/ui/stream)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates

from agentRelay.auth import require_ui_auth, resolve_base_url
from agentRelay.core.router import STOPPED
from agentRelay.ui.monitor import detail, overview, server_info, utc
from agentRelay.ui.setup_guide import BOT_GUIDE, guides

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["iso"] = lambda dt: utc(dt).isoformat()

router = APIRouter(prefix="/ui", tags=["ui"], dependencies=[Depends(require_ui_auth)])


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request) -> HTMLResponse:
    state = request.app.state
    state.bridges["muse"].refresh_quota_soon()
    ctx = await overview(state)
    ctx["server"] = server_info(state)
    ctx["bot_guide"] = BOT_GUIDE
    # Show the address used to open the dashboard: a server can have several names.
    ctx["guides"] = guides(resolve_base_url(
        dict(request.headers.raw),
        request.url.scheme,
        state.auth_manager.base_url,
        client_host=request.client.host if request.client else None,
        settings=state.settings,
    ))
    return templates.TemplateResponse(request, "dashboard.html", ctx)


def _duration_key(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds >= 3600:
        return f"h:{int(seconds // 3600)}:{int((seconds % 3600) // 60)}"
    if seconds >= 60:
        return f"m:{int(seconds // 60)}:{int(seconds % 60)}"
    if seconds < 1:
        return "<1"
    return f"s:{round(seconds)}"


def _exchanges_etag(ctx: dict) -> str:
    fingerprint = {
        "q": ctx["query"],
        "active": ctx["active"],
        "broken": ctx["broken"],
        "median": _duration_key(ctx["median"]),
        "sample": ctx["sample"],
        "names": ctx["names"],
        "cards": [
            (
                c["seen"],
                c["agent"].id,
                c["agent"].display_name,
                c["agent"].status,
                utc(c["last"]).isoformat() if c["last"] else None,
                _duration_key(c["typical"]),
                c["quota"],
                utc(c["login"]).isoformat() if c["login"] else None,
                c["issue"],
            )
            for c in ctx["cards"]
        ],
        "rows": [
            (
                r["source"],
                r["task"].id,
                r["task"].to_agent,
                r["task"].title,
                utc(r["task"].created_at).isoformat(),
                r["active"],
                r["problem"],
                r["state"],
                r["follow_up"],
                _duration_key(r["total"]),
            )
            for r in ctx["rows"]
        ],
    }
    raw = json.dumps(fingerprint, separators=(",", ":"), sort_keys=True).encode()
    return f'"{hashlib.sha256(raw).hexdigest()[:24]}"'


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    target = etag.removeprefix("W/").strip()
    for raw in header.split(","):
        candidate = raw.strip()
        if candidate == "*" or candidate.removeprefix("W/").strip() == target:
            return True
    return False


@router.get("/partials/exchanges", response_class=HTMLResponse)
async def exchanges_panel(request: Request, q: str | None = None) -> Response:
    request.app.state.bridges["muse"].refresh_quota_soon()
    ctx = await overview(request.app.state, q=q)
    etag = _exchanges_etag(ctx)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    html = templates.get_template("exchanges.html").render({"request": request, **ctx})
    return HTMLResponse(content=html, headers=headers)


@router.get("/partials/exchange/{task_id}", response_class=HTMLResponse)
async def exchange_panel(request: Request, task_id: str) -> HTMLResponse:
    state = request.app.state
    task = await state.repository.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Exchange not found")
    return templates.TemplateResponse(request, "exchange.html", await detail(state, task))


def _origin_tuple(url: str, *, strict_origin: bool = False) -> tuple[str, str, int] | None:
    """Parse an http(s) URL or Origin header into a normalized (scheme, host, port) tuple."""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if strict_origin and (
        parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
    ):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, parsed.hostname.lower(), port)


def _expected_origins(request: Request) -> set[tuple[str, str, int]]:
    """Derive trusted same-origin tuples from the resolved external URL and request URL."""
    auth_manager = request.app.state.auth_manager
    resolved = resolve_base_url(
        dict(request.headers.raw), request.url.scheme, auth_manager.base_url,
        client_host=request.client.host if request.client else None,
        settings=auth_manager.settings,
    )
    origins: set[tuple[str, str, int]] = set()
    resolved_origin = _origin_tuple(resolved) or _origin_tuple(str(request.url))
    if resolved_origin is not None:
        origins.add(resolved_origin)
    if not auth_manager.settings.is_local():
        configured_origin = _origin_tuple(auth_manager.base_url)
        if configured_origin is not None:
            origins.add(configured_origin)
    return origins


def _is_admin_bearer(request: Request) -> bool:
    """Return True when the request is authenticated with a valid admin Bearer token."""
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("bearer "):
        return False
    principal = request.app.state.auth_manager.authenticate_bearer(auth_header[7:].strip())
    return principal is not None and principal.is_admin


def same_site(request: Request) -> None:
    """Browsers resend Basic credentials, so a form on another site must not change anything."""
    sec_fetch_site = request.headers.get("sec-fetch-site")
    if sec_fetch_site is not None:
        if sec_fetch_site.strip().lower() != "same-origin":
            raise HTTPException(status_code=403, detail="Cross-site request refused")
        return

    expected = _expected_origins(request)
    origin = request.headers.get("origin")
    if origin is not None:
        parsed_origin = _origin_tuple(origin, strict_origin=True)
        if parsed_origin is None or parsed_origin not in expected:
            raise HTTPException(status_code=403, detail="Cross-site request refused")
        return

    referer = request.headers.get("referer")
    if referer is not None:
        parsed_referer = _origin_tuple(referer)
        if parsed_referer is None or parsed_referer not in expected:
            raise HTTPException(status_code=403, detail="Cross-site request refused")
        return

    if _is_admin_bearer(request):
        return

    raise HTTPException(status_code=403, detail="Cross-site request refused")


@router.post("/stop/{task_id}", dependencies=[Depends(same_site)])
async def ui_stop(request: Request, task_id: str) -> JSONResponse:
    task = await request.app.state.router.cancel_task(task_id, STOPPED)
    if task is None:
        raise HTTPException(status_code=404, detail="Exchange not found")
    return JSONResponse({"id": task.id})


@router.post("/again/{task_id}", dependencies=[Depends(same_site)])
async def ui_send_again(
    request: Request, task_id: str, title: str = Form(...), instructions: str = Form(...)
) -> JSONResponse:
    state = request.app.state
    task = await state.repository.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Exchange not found")
    try:
        copy = await state.router.send_again(task, title, instructions)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return JSONResponse({"id": copy.id})


@router.post("/dispatch", dependencies=[Depends(same_site)])
async def ui_dispatch_task(
    request: Request,
    from_agent: str = Form(...),
    to_agent: str = Form(...),
    title: str = Form(...),
    instructions: str = Form(...),
) -> JSONResponse:
    try:
        task, _ = await request.app.state.router.assign_task(
            from_agent=from_agent,
            to_agent=to_agent,
            title=title,
            instructions=instructions,
            wake_target=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse({"id": task.id})


@router.get("/stream")
async def ui_sse_stream(request: Request) -> StreamingResponse:
    """Server-Sent Events stream for live updates."""
    event_bus = request.app.state.event_bus

    async def event_generator() -> AsyncIterator[str]:
        yield "event: connected\ndata: {}\n\n"
        async with event_bus.subscribe() as queue:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    payload = json.dumps(event.model_dump(mode="json"))
                    yield f"event: {event.event_type}\ndata: {payload}\n\n"
                except TimeoutError:
                    yield ": keep-alive\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

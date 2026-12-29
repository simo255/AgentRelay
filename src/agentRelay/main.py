"""Main FastAPI application wiring DB, EventBus, Bridges, MCP Server, API, and UI."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentRelay import __version__
from agentRelay.acp.roster import RosterBroker
from agentRelay.alerts import AlertMonitor
from agentRelay.api.routes_tasks import router as tasks_router
from agentRelay.api.routes_turn import router as turn_router
from agentRelay.api.routes_wake import router as wake_router
from agentRelay.auth import (
    AuthManager,
    MCPAuthMiddleware,
    create_oauth_router,
    require_ui_auth,
)
from agentRelay.bridges.dots_bridge import DotsBridge
from agentRelay.bridges.gemini_bridge import GeminiBridge
from agentRelay.bridges.grok_bridge import GrokBridge
from agentRelay.bridges.inbox_bridge import InboxBridge
from agentRelay.bridges.mausbot_bridge import MausBotBridge
from agentRelay.bridges.muse_bridge import MuseBridge
from agentRelay.bridges.openbot_alerts import OpenBotAlerts
from agentRelay.config import Settings, get_settings
from agentRelay.core.agents import BOT_ID_SETTINGS
from agentRelay.core.event_bus import EventBus
from agentRelay.core.router import CHAT_TIMEOUT, AgentRouter
from agentRelay.db.database import create_engine_and_sessionmaker, init_db
from agentRelay.db.models import utc_now
from agentRelay.db.repository import AgentRelayRepository
from agentRelay.files import FileStore
from agentRelay.files import router as files_router
from agentRelay.mcp_server.events import MCPEventManager
from agentRelay.mcp_server.server import (
    MCPEventsMiddleware,
    build_streamable_http_app,
    create_mcp_server,
)
from agentRelay.ui.monitor import agent_status
from agentRelay.ui.routes_ui import router as ui_router

logger = logging.getLogger(__name__)
PURGE_EVERY_SEC = 86400
ABANDONED_CHECK_SEC = 300
# Four times the longest default wait of the gateway, which can be set higher.
ABANDONED_AFTER_SEC = 7200


async def purge_daily(repository: AgentRelayRepository, files: FileStore, days: int) -> None:
    """Delete old data at startup, then once a day."""
    while True:
        try:
            tasks, events = await repository.purge(days)
            if tasks or events:
                logger.info("Deleted %s tasks and %s events over %s days old", tasks, events, days)
            if removed := await asyncio.to_thread(files.purge, days):
                logger.info("Deleted %s files over %s days old", removed, days)
        except Exception:
            logger.exception("Cleanup of old data failed")
        await asyncio.sleep(PURGE_EVERY_SEC)


async def close_abandoned_chats(router: AgentRouter) -> None:
    """Close the messages of gateways that were killed. A late reply is still accepted."""
    while True:
        try:
            before = utc_now() - timedelta(seconds=ABANDONED_AFTER_SEC)
            for task_id in await router.repository.abandoned_chats(before):
                await router.cancel_task(task_id, CHAT_TIMEOUT)
                logger.info("Closed the abandoned chat message %s", task_id)
        except Exception:
            logger.exception("Closing abandoned chat messages failed")
        await asyncio.sleep(ABANDONED_CHECK_SEC)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the AgentRelay FastAPI application."""
    cfg = settings or get_settings()
    engine, session_factory = create_engine_and_sessionmaker(cfg.database_url)
    repository = AgentRelayRepository(session_factory)
    event_bus = EventBus()
    auth_manager = AuthManager(cfg)
    mcp_event_manager = MCPEventManager(
        event_webhook_url=cfg.dots_event_webhook_url,
        subscriptions_path=cfg.mcp_subscriptions_path,
    )

    mausbot_bridge = MausBotBridge(
        webhook_url=cfg.mausbot_webhook_url,
        webhook_secret=cfg.mausbot_webhook_secret,
        mcp_url=cfg.mausbot_mcp_url,
        timeout_sec=cfg.mausbot_timeout_sec,
    )
    openbot_channel = OpenBotAlerts(
        cfg.openbot_webhook_url,
        cfg.openbot_webhook_secret,
        timeout_sec=cfg.mausbot_timeout_sec,
    )
    bridges = {
        "dots": DotsBridge(
            event_manager=mcp_event_manager,
            mcp_events_enabled=cfg.dots_mcp_events_enabled,
        ),
        "duet": InboxBridge("duet"),
        "gemini": GeminiBridge(
            cfg.gemini_session_path,
            cfg.gemini_profile_path,
            cfg.gemini_chrome_user,
        ),
        "grok": GrokBridge(
            cfg.grok_webhook_url,
            cfg.grok_webhook_secret,
            timeout_sec=cfg.mausbot_timeout_sec,
        ),
        "muse": MuseBridge(cfg.muse_session_path, cfg.muse_browser_venv),
        "mausbot": (
            mausbot_bridge
            if mausbot_bridge.retry_wake
            else (openbot_channel if openbot_channel.retry_wake else mausbot_bridge)
        ),
    }

    agent_router = AgentRouter(
        repository=repository,
        event_bus=event_bus,
        bridges=bridges,
    )
    files = FileStore(cfg.files_path, cfg.hub_base_url)
    roster = RosterBroker(
        agent_router,
        {key: getattr(cfg, name.lower()) for key, name in BOT_ID_SETTINGS.items()},
    )
    bridges["dots"].live_scope = roster.live_scope
    bridges["gemini"].bind(agent_router, roster, files)
    if cfg.muse_ws_bundle and cfg.muse_session_path:
        from agentRelay.bridges.muse_direct import MuseDirect
        agent_router.muse_direct = MuseDirect(
            agent_router, roster, cfg.muse_ws_bundle, files
        )
        bridges["muse"].quota_bundle = str(Path(cfg.muse_ws_bundle).with_name("quota.cjs"))
    mcp_bundle = create_mcp_server(agent_router, roster, files)
    mcp_asgi_app = build_streamable_http_app(mcp_bundle.server, cfg.mcp_max_body_bytes)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg.validate_secrets()
        await init_db(engine, session_factory)
        jobs = [asyncio.create_task(close_abandoned_chats(agent_router))]
        if cfg.retention_days:
            jobs.append(asyncio.create_task(purge_daily(repository, files, cfg.retention_days)))
        if cfg.alerts_enabled and (cfg.mausbot_webhook_url or cfg.openbot_webhook_url):
            monitor = AlertMonitor(app.state)
            jobs.append(asyncio.create_task(monitor.run()))
            if agent_router.muse_direct:
                agent_router.muse_direct.on_approval = monitor.approval_needed
        async with mcp_bundle.server.session_manager.run(), roster.listen(cfg.relay_socket):
            try:
                await agent_router.start()
                yield
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
                await agent_router.close()
                await bridges["muse"].close()
                await bridges["gemini"].close()
                await bridges["grok"].close()
                await mausbot_bridge.close()
                await openbot_channel.close()
                await mcp_event_manager.close()
                await engine.dispose()

    app = FastAPI(
        title="AgentRelay",
        version=__version__,
        description="Open-source multi-agent MCP gateway for OpenMausBot.",
        docs_url="/docs" if cfg.docs_enabled else None,
        redoc_url="/redoc" if cfg.docs_enabled else None,
        openapi_url="/openapi.json" if cfg.docs_enabled else None,
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.started_at = time.monotonic()
    app.state.engine = engine
    app.state.session_factory = session_factory
    app.state.repository = repository
    app.state.files = files
    app.state.event_bus = event_bus
    app.state.auth_manager = auth_manager
    app.state.mcp_event_manager = mcp_event_manager
    app.state.bridges = bridges
    bridges["muse"].last_poll = lambda: getattr(app.state, "muse_polled_at", None)

    async def muse_pending() -> bool:
        count, _ = await repository.gateway_signal("muse")
        return count > 0

    bridges["muse"].pending = muse_pending
    # Where each chat app receives alerts.
    app.state.alert_channels = {
        "mausbot": mausbot_bridge,
        "openbot": openbot_channel,
    }
    app.state.roster = roster
    app.state.router = agent_router
    agent_router.agent_status = lambda agent: agent_status(agent, app.state)
    app.state.mcp_bundle = mcp_bundle

    @app.get("/", include_in_schema=False, dependencies=[Depends(require_ui_auth)])
    async def root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/ui")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "agentRelay", "version": __version__}

    app.include_router(create_oauth_router(auth_manager))
    app.include_router(tasks_router)
    app.include_router(wake_router)
    app.include_router(turn_router)
    app.include_router(files_router)
    app.include_router(ui_router)

    # Mount MCP Streamable HTTP server protected by Bearer / OAuth 2.1 middleware + MCP Events
    app.mount(
        "/mcp",
        MCPAuthMiddleware(
            MCPEventsMiddleware(
                mcp_asgi_app,
                mcp_event_manager,
                max_body_bytes=cfg.mcp_max_body_bytes,
            ),
            auth_manager,
        ),
    )

    class MCPPathNormalizeMiddleware:
        """Rewrite /mcp -> /mcp/ before Starlette routing to avoid 307 redirects."""

        def __init__(self, inner: ASGIApp) -> None:
            self.inner = inner

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http" and scope.get("path") == "/mcp":
                scope = dict(scope)
                scope["path"] = "/mcp/"
                scope["raw_path"] = b"/mcp/"
            await self.inner(scope, receive, send)

    class SecurityHeadersMiddleware:
        """Attach baseline HTTP security headers to all responses."""

        def __init__(self, inner: ASGIApp) -> None:
            self.inner = inner

        async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await self.inner(scope, receive, send)
                return

            async def send_with_headers(message: Message) -> None:
                if message["type"] == "http.response.start":
                    hdrs = list(message.get("headers", []))
                    hdrs.extend(
                        [
                            (b"x-content-type-options", b"nosniff"),
                            (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer"),
                        ]
                    )
                    message = {**message, "headers": hdrs}
                await send(message)

            await self.inner(scope, receive, send_with_headers)

    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(MCPPathNormalizeMiddleware)

    return app


app = create_app()

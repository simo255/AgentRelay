"""WebSocket the gateway keeps open during a turn of a remote app, so the agent asks teammates."""

import asyncio

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from agentRelay.acp.roster import SocketWriter

router = APIRouter()


@router.websocket("/api/turn")
async def remote_turn(websocket: WebSocket) -> None:
    state = websocket.app.state
    scheme, _, token = websocket.headers.get("authorization", "").partition(" ")
    principal = state.auth_manager.authenticate_bearer(token) if scheme == "Bearer" else None
    # Only the gateway has the admin token. A cloud agent must not open a channel for itself.
    if principal is None or not principal.is_admin:
        await websocket.close(1008)
        return
    await websocket.accept()
    reader = asyncio.StreamReader()

    async def pump() -> None:
        try:
            while True:
                reader.feed_data((await websocket.receive_text()).encode() + b"\n")
        except (WebSocketDisconnect, RuntimeError, KeyError):
            pass
        finally:
            reader.feed_eof()

    pumping = asyncio.create_task(pump())
    try:
        await state.roster.accept_remote(reader, SocketWriter(websocket))
    finally:
        gone = pumping.done()
        pumping.cancel()
        await asyncio.gather(pumping, return_exceptions=True)
        if not gone:
            await websocket.close()

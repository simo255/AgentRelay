"""REST endpoints for tasks and hub status."""

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from agentRelay import __version__
from agentRelay.auth import AuthenticatedPrincipal, require_api_auth, require_api_principal
from agentRelay.core.agents import normalize_agent
from agentRelay.core.router import CHAT_TIMEOUT, AgentRouter
from agentRelay.core.schemas import DispatchResult, HubStatusRead, TaskCreate, TaskRead, TaskSubmit
from agentRelay.files import (
    INBOUND_MAX_READS,
    INBOUND_TTL_SEC,
    TOO_LARGE,
    file_link,
    named,
    read_limited,
    safe_name,
)
from agentRelay.ui.monitor import agent_issue, agent_status, quota_text
from agentRelay.ui.problems import PROBLEMS

router = APIRouter(prefix="/api", tags=["tasks"], dependencies=[Depends(require_api_auth)])


def _get_router(request: Request) -> AgentRouter:
    return request.app.state.router


async def _readable_task(
    task_id: str,
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
    agent_router: AgentRouter = Depends(_get_router),
) -> TaskRead:
    """Load a task for its sender, its recipient or the admin token.

    Others get the same answer as for a missing task, so they cannot test which IDs exist.
    """
    task = await agent_router.repository.get_task(task_id)
    if task is None or not (
        principal.is_admin or principal.agent_id in {task.from_agent, task.to_agent}
    ):
        raise HTTPException(status_code=404, detail="Task not found")
    return task


async def _sent_task(
    task: TaskRead = Depends(_readable_task),
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
) -> TaskRead:
    """Load a task that only its sender or the admin token may control."""
    if not principal.is_admin and principal.agent_id != task.from_agent:
        raise HTTPException(status_code=403, detail="Only the sender can do this")
    return task


@router.get("/status", response_model=HubStatusRead)
async def get_status(agent_router: AgentRouter = Depends(_get_router)) -> HubStatusRead:
    return await agent_router.get_hub_status()


@router.get("/agents/{agent_id}/status")
async def get_agent_status(
    agent_id: str,
    request: Request,
    agent_router: AgentRouter = Depends(_get_router),
) -> dict[str, Any]:
    """Return status, issue, pending count, and Muse quota snapshot for one agent."""
    try:
        canonical = normalize_agent(agent_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Agent not found") from exc
    agent = await agent_router.repository.get_agent(canonical)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    state = request.app.state
    pending = (await agent_router.repository.count_pending_tasks_by_agent()).get(canonical, 0)
    status = agent_status(agent, state)
    issue = agent_issue(
        canonical, state, has_traffic=pending > 0 or agent.last_seen_at is not None
    )
    problem = PROBLEMS.get(issue) if issue else None
    quota_payload: dict[str, Any] | None = None
    if canonical == "muse":
        muse = state.bridges["muse"]
        if muse.quota is None:
            muse.refresh_quota_soon()
        if muse.quota is not None:
            quota_payload = {
                "percent": muse.quota["percent"],
                "plan": muse.quota.get("plan"),
                "reset": muse.quota.get("reset"),
                "status": muse.quota.get("status"),
                "topup_label": muse.quota.get("topup_label"),
                "text": quota_text(muse.quota),
            }
    return {
        "agent_id": agent.id,
        "display_name": agent.display_name,
        "status": status,
        "pending_tasks": pending,
        "issue": issue,
        "issue_title": problem.title if problem else None,
        "quota": quota_payload,
        "version": __version__,
    }


@router.get("/tasks", response_model=list[TaskRead])
async def list_tasks(
    agent_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
    agent_router: AgentRouter = Depends(_get_router),
) -> list[TaskRead]:
    return await agent_router.repository.list_tasks(
        agent_id=agent_id,
        status=status,
        limit=limit,
        participant=None if principal.is_admin else principal.agent_id,
    )


@router.post("/files", status_code=201)
async def upload_inbound_file(
    request: Request,
    name: str = Query(default="file", min_length=1, max_length=255),
    private: bool = Query(default=False),
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
) -> dict[str, Any]:
    """Store an attachment sent from an ACP chat app (admin gateway token only)."""
    if not principal.is_admin:
        raise HTTPException(status_code=403, detail="Admin token required")
    mime = request.headers.get("content-type", "").split(";")[0].strip()
    try:
        body = await read_limited(request.stream())
    except ValueError as exc:
        raise HTTPException(
            status_code=413 if str(exc) == TOO_LARGE else 400, detail=str(exc)
        ) from None
    if not body:
        raise HTTPException(status_code=400, detail="The file is empty")
    stored_name = safe_name(named(name, mime))
    if private:
        file_id = await asyncio.to_thread(
            request.app.state.files.save_private,
            stored_name,
            body,
            mime,
            ttl_sec=INBOUND_TTL_SEC,
        )
        return {
            "file_id": file_id,
            "name": stored_name,
            "mime_type": mime or "application/octet-stream",
            "size": len(body),
            "expires_in_sec": INBOUND_TTL_SEC,
        }
    url = await asyncio.to_thread(
        request.app.state.files.save,
        stored_name,
        body,
        ttl_sec=INBOUND_TTL_SEC,
        max_reads=INBOUND_MAX_READS,
    )
    return {
        "url": url,
        "name": stored_name,
        "size": len(body),
        "link": file_link(url),
        "expires_in_sec": INBOUND_TTL_SEC,
        "max_reads": INBOUND_MAX_READS,
    }


@router.get("/tasks/{task_id}", response_model=TaskRead)
async def get_task(task: TaskRead = Depends(_readable_task)) -> TaskRead:
    return task


@router.get("/tasks/{task_id}/progress")
async def get_progress(
    task: TaskRead = Depends(_readable_task),
    seen: int = Query(default=0, ge=0),
    wait: float = Query(default=0.0, ge=0.0, le=30.0),
    agent_router: AgentRouter = Depends(_get_router),
) -> dict[str, str | int | None]:
    """Return the latest note of the agent, after waiting for one the caller has not seen."""
    notes = await agent_router.wait_for_progress(task.id, seen, wait)
    return {"note": notes[-1] if notes else None, "count": len(notes)}


@router.get("/tasks/{task_id}/stream")
async def stream_task(
    task: TaskRead = Depends(_readable_task),
    offset: int = Query(default=0, ge=0),
    wait: float = Query(default=0.0, ge=0.0, le=30.0),
    agent_router: AgentRouter = Depends(_get_router),
) -> dict[str, Any]:
    """Return streamed text chunks emitted after `offset`, waiting up to `wait` seconds."""
    text, next_offset, done = await agent_router.wait_for_stream(task.id, offset, wait)
    return {"text": text, "offset": next_offset, "done": done}


@router.post("/tasks", status_code=201)
async def create_task(
    payload: TaskCreate,
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
    agent_router: AgentRouter = Depends(_get_router),
) -> dict[str, Any]:
    try:
        task, dispatch_result = await agent_router.assign_task(
            from_agent=payload.from_agent,
            to_agent=payload.to_agent,
            title=payload.title,
            instructions=payload.instructions,
            parent_task_id=payload.parent_task_id,
            wake_target=payload.wake_target,
            notify_origin=payload.notify_origin,
            # Only the gateway has the admin token.
            app=payload.app if principal.is_admin else None,
            thread_key=payload.thread_key if principal.is_admin else None,
            attachment_ids=payload.attachment_ids if principal.is_admin else [],
            reasoning_effort=payload.reasoning_effort if principal.is_admin else None,
            caller_principal=principal,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "task": task.model_dump(mode="json"),
        "dispatch": dispatch_result.model_dump(mode="json") if dispatch_result else None,
    }


@router.post("/tasks/{task_id}/dispatch", response_model=DispatchResult)
async def dispatch_task(
    task: TaskRead = Depends(_sent_task),
    agent_router: AgentRouter = Depends(_get_router),
) -> DispatchResult:
    return await agent_router.dispatch(task)


class SteeringInput(BaseModel):
    text: str = Field(min_length=1, max_length=32000)


@router.post("/tasks/{task_id}/steer")
async def steer_task(
    task_id: str, payload: SteeringInput,
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
    agent_router: AgentRouter = Depends(_get_router),
) -> dict[str, bool]:
    if not principal.is_admin and principal.agent_id != "mausbot":
        raise HTTPException(status_code=403, detail="MausBot only")
    if not payload.text.strip() or not await agent_router.steer_task(task_id, payload.text):
        raise HTTPException(status_code=409, detail="No active MausBot to Dots turn")
    return {"accepted": True}


@router.post("/tasks/{task_id}/submit", response_model=TaskRead)
async def submit_task(
    task_id: str,
    payload: TaskSubmit,
    principal: AuthenticatedPrincipal = Depends(require_api_principal),
    agent_router: AgentRouter = Depends(_get_router),
) -> TaskRead:
    try:
        return await agent_router.submit_task(
            task_id=task_id,
            agent_id=payload.agent_id,
            result=payload.result,
            status=payload.status,
            error_message=payload.error_message,
            caller_principal=principal,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get(
    "/tasks/{task_id}/wait", response_model=TaskRead, dependencies=[Depends(_readable_task)]
)
async def wait_for_task(
    task_id: str,
    timeout: float = Query(default=60.0, ge=0.1, le=300.0),
    agent_router: AgentRouter = Depends(_get_router),
) -> TaskRead:
    """Block until the task completes/fails or the timeout expires."""
    try:
        task = await agent_router.wait_for_task(task_id=task_id, timeout_sec=timeout)
    except TimeoutError as exc:
        raise HTTPException(status_code=408, detail=str(exc)) from exc
    except asyncio.CancelledError as exc:
        # Uvicorn gives a reason when it stops. Any other cancel comes from the caller.
        if not exc.args:
            raise
        # The gateway waits after a 503, but a 500 would end its chat.
        raise HTTPException(status_code=503, detail="Server is restarting") from None
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.post(
    "/tasks/{task_id}/cancel", response_model=TaskRead, dependencies=[Depends(_sent_task)]
)
async def cancel_task(
    task_id: str,
    reason: Literal["timeout"] | None = None,
    agent_router: AgentRouter = Depends(_get_router),
) -> TaskRead:
    """Cancel a pending/dispatched task. With reason=timeout, a late reply is still accepted."""
    if reason == "timeout":
        task = await agent_router.cancel_task(task_id, CHAT_TIMEOUT)
    else:
        task = await agent_router.cancel_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task

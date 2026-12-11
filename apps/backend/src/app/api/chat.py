"""对话接口（P2）：会话、SSE 发消息、历史分页、删除与取消。

鉴权沿用 E2 模式：Router 级 ``require_authenticated`` + ``enforce_rate_limit``，
项目级使用 ``authorize_project_action``。会话按客户端隔离，管理员可跨客户端。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from logging import getLogger

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app.api.deps import authorize_project_action, enforce_rate_limit, require_authenticated
from app.schemas.access import PROJECT_ID_PATTERN
from core.errors import NotFoundError
from core.security.principal import (
    ACTION_E5_CHAT_MANAGE,
    ACTION_E5_CHAT_READ,
    ACTION_E5_CHAT_SEND,
)
from core.tasks import spawn_unmanaged_task
from modules.chat.agent_runner import ChatAgentRunner, ChatAgentRunPlan
from modules.chat.models import CHAT_MESSAGE_FAILED
from modules.chat.service import (
    ChatService,
    ChatTurnPlan,
    format_message,
    format_session,
)
from modules.chat.streaming import ChatStreamEvent

router = APIRouter(
    tags=["chat"],
    dependencies=[Depends(require_authenticated), Depends(enforce_rate_limit)],
)

logger = getLogger(__name__)

_ERRORS = {
    401: {"description": "认证失败"},
    403: {"description": "无项目访问或权限不足（PROJECT_ACCESS_DENIED / PERMISSION_DENIED）"},
    404: {"description": "会话不存在（NOT_FOUND）"},
    409: {"description": "会话正在生成（RESOURCE_LOCK_CONFLICT）"},
    422: {"description": "请求参数校验失败（VALIDATION_FAILED）"},
    429: {"description": "触发限流（RATE_LIMITED）"},
}

_MESSAGE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"

# SSE 心跳间隔：必须明显小于客户端（Godot）90s 的空闲超时。
SSE_HEARTBEAT_SECONDS = 15.0
# 流结束时的 pump 清理预算：与 run_registry.cancel 默认等待一致，不新增全局 Shutdown 预算。
SSE_PUMP_SETTLE_TIMEOUT = 2.0
_SSE_STREAM_END = object()


class CreateSessionRequest(BaseModel):
    project_id: str = Field(..., pattern=PROJECT_ID_PATTERN)
    title: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=128)
    retention_days: int | None = Field(default=None, ge=1, le=90)


class BudgetRequest(BaseModel):
    max_tokens: int | None = Field(default=None, ge=1)
    max_cost: float | None = Field(default=None, ge=0)


class SendMessageRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=32000)
    client_message_id: str | None = Field(default=None, pattern=_MESSAGE_ID_PATTERN)
    referenced_files: list[str] = Field(default_factory=list, max_length=64)
    model: str | None = Field(default=None, max_length=128)
    budget: BudgetRequest | None = None
    agent: bool = Field(
        default=False,
        description="为 true 时本轮触发内置 Agent 执行（读项目 / 提改动 / 审批 / 执行 / 汇报）",
    )

    @field_validator("referenced_files")
    @classmethod
    def _validate_files(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item.startswith(("res://", "user://")):
                raise ValueError("referenced_files 必须以 res:// 或 user:// 开头")
        return value


class ApprovalDecisionRequest(BaseModel):
    decision: str = Field(..., pattern="^(APPROVE_ONCE|APPROVE_SESSION|REJECT)$")
    reason: str | None = Field(default=None, max_length=500)


def _chat(request: Request) -> ChatService:
    return request.app.state.services.get("chat_service", ChatService)


def _agent_runner(request: Request) -> ChatAgentRunner:
    return request.app.state.services.get("chat_agent_runner", ChatAgentRunner)


def _is_admin(request: Request) -> bool:
    principal = getattr(request.state, "principal", None)
    return principal is not None and principal.role == "admin"


def _principal_client_id(request: Request) -> str:
    return request.state.principal.client_id


def _ensure_owner(request: Request, client_id: str) -> None:
    if _is_admin(request):
        return
    if client_id != _principal_client_id(request):
        raise NotFoundError("会话不存在")


@router.post(
    "/chat/sessions",
    summary="新建对话会话",
    description="为指定项目与当前客户端创建会话，返回会话视图。",
    status_code=status.HTTP_201_CREATED,
    responses=_ERRORS,
)
async def create_chat_session(payload: CreateSessionRequest, request: Request) -> dict:
    await authorize_project_action(request, payload.project_id, ACTION_E5_CHAT_SEND)
    view = await _chat(request).create_session(
        payload.project_id,
        _principal_client_id(request),
        title=payload.title,
        model=payload.model,
        retention_days=payload.retention_days,
    )
    return format_session(view)


@router.get(
    "/chat/sessions",
    summary="列出对话会话",
    description="按项目列出会话；非管理员仅能看到自己客户端的会话。",
    responses=_ERRORS,
)
async def list_chat_sessions(
    request: Request,
    project_id: str = Query(..., pattern=PROJECT_ID_PATTERN),
    session_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict:
    await authorize_project_action(request, project_id, ACTION_E5_CHAT_READ)
    client_id = None if _is_admin(request) else _principal_client_id(request)
    items, total = await _chat(request).list_sessions(
        project_id, client_id=client_id, status=session_status, limit=limit, offset=offset
    )
    return {
        "items": [format_session(item) for item in items],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get(
    "/chat/sessions/{session_id}/messages",
    summary="查询对话历史",
    description="按序列正序分页返回会话消息，可用于断线后拉取已落库内容。",
    responses=_ERRORS,
)
async def list_chat_messages(
    session_id: str,
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_READ)
    _ensure_owner(request, view.client_id)
    items, total = await service.list_messages(session_id, limit=limit, offset=offset)
    return {
        "session_id": session_id,
        "items": [format_message(item) for item in items],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.delete(
    "/chat/sessions/{session_id}",
    summary="删除对话会话",
    description="删除会话及其全部消息。",
    responses=_ERRORS,
)
async def delete_chat_session(session_id: str, request: Request) -> dict:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_MANAGE)
    _ensure_owner(request, view.client_id)
    deleted = await service.delete_session(session_id, project_id=view.project_id)
    return {"session_id": session_id, "deleted": deleted}


@router.post(
    "/chat/sessions/{session_id}/cancel",
    summary="取消当前生成",
    description="取消会话内正在进行的生成；无进行中生成时返回 cancelled=false。",
    responses=_ERRORS,
)
async def cancel_chat_session(session_id: str, request: Request) -> dict:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_SEND)
    _ensure_owner(request, view.client_id)
    cancelled = await service.cancel(
        session_id,
        project_id=view.project_id,
        client_id=None if _is_admin(request) else _principal_client_id(request),
    )
    return {"session_id": session_id, "cancelled": cancelled}


@router.post(
    "/chat/sessions/{session_id}/messages",
    summary="发送消息（SSE 流式回复）",
    description="发送用户消息并返回 text/event-stream；事件顺序符合 P0 对话契约。",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "SSE 事件流",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        },
        **_ERRORS,
    },
)
async def send_chat_message(
    session_id: str, payload: SendMessageRequest, request: Request
) -> StreamingResponse:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_SEND)
    _ensure_owner(request, view.client_id)
    plan = await service.begin_turn(
        session_id,
        project_id=view.project_id,
        client_id=None if _is_admin(request) else _principal_client_id(request),
        content=payload.content,
        client_message_id=payload.client_message_id,
        referenced_files=payload.referenced_files,
        model=payload.model,
        budget=payload.budget.model_dump() if payload.budget is not None else None,
    )
    budget = payload.budget.model_dump() if payload.budget is not None else None
    if payload.agent:
        runner = _agent_runner(request)
        try:
            run = await runner.prepare(
                plan,
                content=payload.content,
                budget=budget,
                auth_session_id=request.state.principal.session_id or "",
                client_id=_principal_client_id(request),
            )
        except Exception as exc:
            await service.finalize_agent_turn(
                plan,
                content="",
                status=CHAT_MESSAGE_FAILED,
                error_code=getattr(exc, "code", "AGENT_PREPARE_FAILED"),
            )
            raise
        return StreamingResponse(
            _stream_agent_events(runner, plan, run),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )
    return StreamingResponse(
        _stream_events(service, plan),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/chat/sessions/{session_id}/approvals/{approval_id}",
    summary="回复 Agent 审批（允许一次 / 允许本会话 / 拒绝）",
    description="写文件与执行命令前的 Godot 弹窗调用；超时未响应按拒绝处理。",
    responses=_ERRORS,
)
async def decide_chat_approval(
    session_id: str,
    approval_id: str,
    payload: ApprovalDecisionRequest,
    request: Request,
) -> dict:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_SEND)
    _ensure_owner(request, view.client_id)
    return await _agent_runner(request).decide(
        session_id,
        approval_id,
        decision=payload.decision,
        actor_id=_principal_client_id(request),
        reason=payload.reason,
    )


@router.post(
    "/chat/sessions/{session_id}/resume",
    summary="断线后按检查点恢复执行",
    description="仅在等待审批且审批已通过时重放待执行动作，已完成动作不会重复执行。",
    responses=_ERRORS,
)
async def resume_chat_session(session_id: str, request: Request) -> dict:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_SEND)
    _ensure_owner(request, view.client_id)
    return await _agent_runner(request).resume(session_id, project_id=view.project_id)


@router.get(
    "/chat/sessions/{session_id}/runs",
    summary="查询执行轨迹",
    description="返回会话内 Agent 实例、执行记录与事件时间线。",
    responses=_ERRORS,
)
async def list_chat_runs(session_id: str, request: Request) -> dict:
    service = _chat(request)
    view = await service.get_session(session_id)
    await authorize_project_action(request, view.project_id, ACTION_E5_CHAT_READ)
    _ensure_owner(request, view.client_id)
    runs = await _agent_runner(request).list_runs(session_id, project_id=view.project_id)
    return {"session_id": session_id, "items": runs, "total": len(runs)}


async def _stream_events(service: ChatService, plan: ChatTurnPlan) -> AsyncIterator[str]:
    async for chunk in _with_heartbeat(service.stream_plan(plan)):
        yield chunk


async def _stream_agent_events(
    runner: ChatAgentRunner, plan: ChatTurnPlan, run: ChatAgentRunPlan
) -> AsyncIterator[str]:
    async for chunk in _with_heartbeat(runner.stream(plan, run)):
        yield chunk


async def _with_heartbeat(
    source: AsyncIterator[ChatStreamEvent],
) -> AsyncIterator[str]:
    """在不产生业务事件的长等待（模型调用 / 审批等待）期间发送 SSE 注释保活。

    Godot 客户端对 SSE 设有空闲超时；审批等待最长可达 5 分钟，中途没有任何
    事件会被客户端判定为断流。注释行不进入事件解析，但能持续刷新空闲计时。
    """
    queue: asyncio.Queue[object] = asyncio.Queue()

    async def pump() -> None:
        try:
            async for event in source:
                queue.put_nowait(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 转发给消费方统一处理
            queue.put_nowait(exc)
        finally:
            queue.put_nowait(_SSE_STREAM_END)

    # SSE pump 是裸任务但持有数据库访问；必须登记，关闭门控不能默认它已结束。
    task = spawn_unmanaged_task(pump(), name="sse-pump")
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=SSE_HEARTBEAT_SECONDS)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if item is _SSE_STREAM_END:
                return
            if isinstance(item, BaseException):
                raise item
            yield _encode(item)
    finally:
        if not task.done():
            task.cancel()
            # 有界等待：pump 顽固不退出时不能无限阻塞请求收尾，
            # 其引用由 unmanaged tracker 保留，关闭门控仍可观测。
            done, _ = await asyncio.wait({task}, timeout=SSE_PUMP_SETTLE_TIMEOUT)
            if done:
                await asyncio.gather(task, return_exceptions=True)
            else:
                logger.warning(
                    "sse pump did not settle within %.2fs: %s",
                    SSE_PUMP_SETTLE_TIMEOUT,
                    task.get_name(),
                )


def _encode(event: ChatStreamEvent) -> str:
    return event.to_sse()

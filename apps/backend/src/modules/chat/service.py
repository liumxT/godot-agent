"""对话服务（P2）：会话、轮次、上下文组装与流式事件映射。

- 会话按 ``project_id + client_id`` 隔离，过期后不可继续；
- 同一会话同一时刻只允许一个生成，重复发送按 ``client_message_id`` 返回同一轮次；
- 模型调用复用 :class:`ModelGatewayService`，不直接接触厂商协议；
- 系统提示词优先取 Prompt 模块的激活版本，缺失时回退内置默认值；
- 上下文复用 :class:`ContextAssemblyService`，超出字符预算时截断。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from logging import getLogger
from typing import Any
from uuid import uuid4

from core.errors import AppError, NotFoundError, ResourceLockConflict, ValidationFailed
from core.security.tokens import ensure_utc, isoformat, utcnow
from core.tasks import spawn_unmanaged_task
from infrastructure.database.service import DatabaseService
from infrastructure.database.transaction import transaction
from modules.chat.models import (
    CHAT_MESSAGE_CANCELLED,
    CHAT_MESSAGE_COMPLETED,
    CHAT_MESSAGE_FAILED,
    CHAT_MESSAGE_STREAMING,
    CHAT_ROLE_ASSISTANT,
    CHAT_ROLE_USER,
    CHAT_SESSION_ACTIVE,
    CHAT_SESSION_EXPIRED,
    ChatMessageModel,
    ChatSessionModel,
)
from modules.chat.repository import ChatMessageRepository, ChatSessionRepository
from modules.chat.streaming import (
    CHAT_EVENT_CANCELLED,
    CHAT_EVENT_COMPLETED,
    CHAT_EVENT_DELTA,
    CHAT_EVENT_FAILED,
    CHAT_EVENT_STARTED,
    CHAT_EVENT_USAGE,
    ChatStreamEvent,
    make_event,
)
from modules.context.service import ContextAssemblyRequest, ContextAssemblyService
from modules.model_gateway.cost import calculate_cost
from modules.model_gateway.gateway import ModelGatewayService
from modules.model_gateway.registry import ModelRegistryService, PriceView
from modules.model_gateway.routing import (
    ModelRoutingRequest,
    ModelRoutingService,
)
from modules.model_gateway.schemas import (
    MESSAGE_ASSISTANT,
    MESSAGE_USER,
    STREAM_CANCELLED,
    STREAM_COMPLETED,
    STREAM_CONTENT_DELTA,
    STREAM_FAILED,
    STREAM_USAGE_UPDATE,
    ModelInvocationRequest,
    ModelMessage,
    ModelUsage,
    StreamEvent,
    TextPart,
)
from modules.project_registry.service import ProjectRegistryService
from modules.prompt.service import PromptService

__all__ = [
    "ChatMessageView",
    "ChatService",
    "ChatSessionView",
    "ChatTurnPlan",
    "format_message",
    "format_session",
]

DEFAULT_SYSTEM_PROMPT = (
    "你是集成在 Godot 编辑器中的开发助手。基于开发者提供的项目上下文作答，"
    "给出可执行的建议；不要臆造文件内容，涉及不确定的信息要明确说明。"
)
_MAX_CONTENT_LENGTH = 32000
_MAX_REFERENCED_FILES = 64
# 流式迭代临时任务（next / cancel wait）的取消收敛预算。
_STREAM_TEMP_TASK_TIMEOUT = 2.0

logger = getLogger(__name__)

_DONE = object()
_CANCELLED = object()


@dataclass(frozen=True, slots=True)
class ChatSessionView:
    session_id: str
    project_id: str
    client_id: str
    title: str | None
    status: str
    model: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime
    message_count: int


@dataclass(frozen=True, slots=True)
class ChatMessageView:
    message_id: str
    session_id: str
    role: str
    content: str
    status: str
    created_at: datetime
    referenced_files: tuple[str, ...]
    tool_calls: tuple[dict[str, Any], ...]
    usage: dict[str, Any] | None
    error_code: str | None


@dataclass
class ChatTurnPlan:
    session: ChatSessionView
    assistant_message_id: str
    request: ModelInvocationRequest | None = None
    cancel_event: asyncio.Event | None = None
    lock: asyncio.Lock | None = None
    price: PriceView | None = None
    replay_content: str | None = None
    replay_usage: dict[str, Any] | None = None
    replay_status: str | None = None
    replay_error_code: str | None = None


class ChatService:
    def __init__(
        self,
        database: DatabaseService,
        *,
        projects: ProjectRegistryService,
        gateway: ModelGatewayService,
        routing: ModelRoutingService,
        registry: ModelRegistryService,
        prompts: PromptService | None = None,
        contexts: ContextAssemblyService | None = None,
        retention_days: int = 7,
        max_messages_per_session: int = 200,
        default_model_key: str = "deepseek-chat",
        default_max_output_tokens: int = 2048,
        history_max_messages: int = 40,
        context_max_chars: int = 4000,
        system_prompt_name: str = "chat.system",
        clock: Any = utcnow,
    ) -> None:
        self._database = database
        self._projects = projects
        self._gateway = gateway
        self._routing = routing
        self._registry = registry
        self._prompts = prompts
        self._contexts = contexts
        self._retention_days = retention_days
        self._max_messages = max_messages_per_session
        self._default_model_key = default_model_key
        self._default_max_output_tokens = default_max_output_tokens
        self._history_max_messages = history_max_messages
        self._context_max_chars = context_max_chars
        self._system_prompt_name = system_prompt_name
        self._clock = clock
        self._locks: dict[str, asyncio.Lock] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}

    # ---- 会话 ----

    async def create_session(
        self,
        project_id: str,
        client_id: str,
        *,
        title: str | None = None,
        model: str | None = None,
        retention_days: int | None = None,
    ) -> ChatSessionView:
        await self._projects.get(project_id)
        model_key = (model or self._default_model_key).strip()
        if not model_key:
            raise ValidationFailed("会话模型不能为空")
        days = retention_days if retention_days is not None else self._retention_days
        if days < 1 or days > 90:
            raise ValidationFailed("retention_days 必须在 1 到 90 之间")
        now = self._clock()
        entity = ChatSessionModel(
            session_id=_new_id("chs_"),
            project_id=project_id,
            client_id=client_id,
            title=title,
            status=CHAT_SESSION_ACTIVE,
            model_key=model_key,
            message_count=0,
            active_turn_id=None,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(days=days),
        )
        async with self._database.session() as session, transaction(session):
            await ChatSessionRepository(session).add(entity)
        return _session_view(entity)

    async def get_session(
        self, session_id: str, *, project_id: str | None = None
    ) -> ChatSessionView:
        async with self._database.session() as session:
            entity = await ChatSessionRepository(session).get(session_id)
        if entity is None:
            raise NotFoundError("会话不存在", details={"session_id": session_id})
        if project_id is not None and entity.project_id != project_id:
            raise NotFoundError("会话不属于指定项目", details={"session_id": session_id})
        return _session_view(entity)

    async def list_sessions(
        self,
        project_id: str,
        *,
        client_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ChatSessionView], int]:
        async with self._database.session() as session:
            rows, total = await ChatSessionRepository(session).list_for_project(
                project_id,
                client_id=client_id,
                status=status,
                limit=limit,
                offset=offset,
            )
        return [_session_view(item) for item in rows], total

    async def delete_session(self, session_id: str, *, project_id: str | None = None) -> bool:
        async with self._database.session() as session, transaction(session):
            repository = ChatSessionRepository(session)
            entity = await repository.get(session_id)
            if entity is None:
                return False
            if project_id is not None and entity.project_id != project_id:
                raise NotFoundError("会话不属于指定项目", details={"session_id": session_id})
            await ChatMessageRepository(session).delete_for_session(session_id)
            await session.delete(entity)
        return True

    async def list_messages(
        self, session_id: str, *, limit: int = 100, offset: int = 0
    ) -> tuple[list[ChatMessageView], int]:
        async with self._database.session() as session:
            rows, total = await ChatMessageRepository(session).list_for_session(
                session_id, limit=limit, offset=offset
            )
        return [_message_view(item) for item in rows], total

    async def latest_assistant_message(self, session_id: str) -> ChatMessageView | None:
        async with self._database.session() as session:
            repository = ChatMessageRepository(session)
            _, total = await repository.list_for_session(session_id, limit=1, offset=0)
            if total <= 0:
                return None
            rows, _ = await repository.list_for_session(session_id, limit=1, offset=total - 1)
        if not rows:
            return None
        view = _message_view(rows[-1])
        return view if view.role == CHAT_ROLE_ASSISTANT else None

    async def finalize_agent_turn(
        self,
        plan: ChatTurnPlan,
        *,
        content: str,
        status: str,
        tool_calls: Sequence[dict[str, Any]] = (),
        usage: dict[str, Any] | None = None,
        error_code: str | None = None,
    ) -> None:
        """Agent 执行轮次收尾：落库助手消息、工具轨迹与 token 用量并释放会话锁。"""

        now = self._clock()
        tool_calls_json = json.dumps(list(tool_calls), ensure_ascii=False) if tool_calls else None
        usage_json = json.dumps(dict(usage), ensure_ascii=False) if usage else None
        async with self._database.session() as session, transaction(session):
            assistant = await session.get(ChatMessageModel, plan.assistant_message_id)
            if assistant is not None:
                assistant.content = content
                assistant.status = status
                if tool_calls_json:
                    assistant.tool_calls_json = tool_calls_json
                assistant.usage_json = usage_json
                assistant.error_code = error_code
                assistant.updated_at = now
            session_entity = await ChatSessionRepository(session).get(plan.session.session_id)
            if session_entity is not None:
                session_entity.active_turn_id = None
                session_entity.updated_at = now
        if self._cancel_events.get(plan.session.session_id) is plan.cancel_event:
            self._cancel_events.pop(plan.session.session_id, None)
        self._release(plan)

    # ---- 轮次 ----

    async def begin_turn(
        self,
        session_id: str,
        *,
        project_id: str,
        client_id: str | None,
        content: str,
        client_message_id: str | None = None,
        referenced_files: Sequence[str] = (),
        model: str | None = None,
        budget: dict[str, Any] | None = None,
    ) -> ChatTurnPlan:
        text = content.strip()
        if not text:
            raise ValidationFailed("消息内容不能为空")
        if len(text) > _MAX_CONTENT_LENGTH:
            raise ValidationFailed("消息内容超过长度限制", details={"limit": _MAX_CONTENT_LENGTH})
        files = list(dict.fromkeys(referenced_files))
        if len(files) > _MAX_REFERENCED_FILES:
            raise ValidationFailed("引用文件数量超过限制", details={"limit": _MAX_REFERENCED_FILES})

        now = self._clock()
        async with self._database.session() as session:
            entity = await ChatSessionRepository(session).get(session_id)
        if entity is None or entity.project_id != project_id:
            raise NotFoundError("会话不存在", details={"session_id": session_id})
        if client_id is not None and entity.client_id != client_id:
            raise NotFoundError("会话不属于当前客户端", details={"session_id": session_id})
        if entity.status != CHAT_SESSION_ACTIVE:
            raise ValidationFailed(
                "会话当前不可用", details={"session_id": session_id, "status": entity.status}
            )
        if ensure_utc(entity.expires_at) <= now:
            await self._mark_expired(session_id)
            raise ValidationFailed("会话已过期", details={"session_id": session_id})
        session_view = _session_view(entity)

        if client_message_id:
            replay = await self._replay_if_duplicate(session_id, client_message_id)
            if replay is not None:
                return replay

        if entity.message_count + 2 > self._max_messages:
            raise ValidationFailed(
                "会话消息数达到上限",
                details={"session_id": session_id, "limit": self._max_messages},
            )

        model_reference = (model or entity.model_key or self._default_model_key).strip()
        routing = await self._routing.select(ModelRoutingRequest(requested_model=model_reference))
        price = await self._model_price(routing.selected_model_id)

        async with self._database.session() as session:
            history = await ChatMessageRepository(session).list_completed_history(
                session_id, limit=self._history_max_messages
            )
        messages = _history_messages(history)
        messages.append(ModelMessage(role=MESSAGE_USER, content=(TextPart(text=text),)))

        system_instructions = await self._system_instructions(session_view, files)
        max_output = self._default_max_output_tokens
        if budget and isinstance(budget.get("max_tokens"), int) and budget["max_tokens"]:
            max_output = int(budget["max_tokens"])

        lock = self._locks.setdefault(session_id, asyncio.Lock())
        if lock.locked():
            raise ResourceLockConflict(
                "会话正在生成回复，请稍后再试", details={"session_id": session_id}
            )
        await lock.acquire()
        try:
            turn_id = _new_id("trn_")
            assistant_id = _new_id("msg_")
            async with self._database.session() as session, transaction(session):
                repository = ChatMessageRepository(session)
                sequence = await repository.latest_sequence(session_id) + 1
                await repository.add(
                    ChatMessageModel(
                        message_id=_new_id("msg_"),
                        session_id=session_id,
                        role=CHAT_ROLE_USER,
                        content=text,
                        status=CHAT_MESSAGE_COMPLETED,
                        sequence=sequence,
                        turn_id=turn_id,
                        client_message_id=client_message_id,
                        referenced_files_json=json.dumps(files, ensure_ascii=False),
                        tool_calls_json=None,
                        usage_json=None,
                        error_code=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
                await repository.add(
                    ChatMessageModel(
                        message_id=assistant_id,
                        session_id=session_id,
                        role=CHAT_ROLE_ASSISTANT,
                        content="",
                        status=CHAT_MESSAGE_STREAMING,
                        sequence=sequence + 1,
                        turn_id=turn_id,
                        client_message_id=None,
                        referenced_files_json="[]",
                        tool_calls_json=None,
                        usage_json=None,
                        error_code=None,
                        created_at=now,
                        updated_at=now,
                    )
                )
                session_entity = await ChatSessionRepository(session).get(session_id)
                if session_entity is not None:
                    session_entity.message_count = session_entity.message_count + 2
                    session_entity.active_turn_id = turn_id
                    session_entity.updated_at = now
        except Exception:
            lock.release()
            raise

        cancel_event = asyncio.Event()
        self._cancel_events[session_id] = cancel_event
        request = ModelInvocationRequest(
            project_id=project_id,
            model_id=routing.selected_model_id,
            model_key=routing.selected_model_key,
            messages=tuple(messages),
            system_instructions=system_instructions,
            max_output_tokens=max_output,
            metadata={"chat_session_id": session_id, "chat_turn_id": turn_id},
            stream=True,
        )
        return ChatTurnPlan(
            session=session_view,
            assistant_message_id=assistant_id,
            request=request,
            cancel_event=cancel_event,
            lock=lock,
            price=price,
        )

    async def stream_plan(self, plan: ChatTurnPlan) -> AsyncIterator[ChatStreamEvent]:
        if plan.replay_content is not None:
            async for event in self._stream_replay(plan):
                yield event
            return

        sequence = 0
        buffer: list[str] = []
        usage: ModelUsage | None = None
        status = CHAT_MESSAGE_COMPLETED
        error_code: str | None = None
        terminated = False
        stream = None

        try:
            yield self._event(
                plan, sequence, CHAT_EVENT_STARTED, {"message_id": plan.assistant_message_id}
            )
            sequence += 1
            assert plan.request is not None
            stream = self._gateway.stream(plan.request)
            while True:
                outcome = await self._next_or_cancel(stream, plan.cancel_event)
                if outcome is _CANCELLED:
                    status = CHAT_MESSAGE_CANCELLED
                    yield self._event(plan, sequence, CHAT_EVENT_CANCELLED, {})
                    sequence += 1
                    terminated = True
                    break
                if outcome is _DONE:
                    if not terminated:
                        if usage is not None:
                            yield self._event(
                                plan, sequence, CHAT_EVENT_USAGE, _usage_payload(usage, plan.price)
                            )
                            sequence += 1
                        yield self._event(plan, sequence, CHAT_EVENT_COMPLETED, {})
                        sequence += 1
                        terminated = True
                    break
                event: StreamEvent = outcome
                if event.type == STREAM_CONTENT_DELTA and event.content_delta:
                    buffer.append(event.content_delta)
                    yield self._event(
                        plan, sequence, CHAT_EVENT_DELTA, {"delta": event.content_delta}
                    )
                    sequence += 1
                elif event.type == STREAM_USAGE_UPDATE:
                    usage = event.usage or usage
                elif event.type == STREAM_COMPLETED:
                    usage = event.usage or usage
                    status = CHAT_MESSAGE_COMPLETED
                    if usage is not None:
                        yield self._event(
                            plan, sequence, CHAT_EVENT_USAGE, _usage_payload(usage, plan.price)
                        )
                        sequence += 1
                    yield self._event(plan, sequence, CHAT_EVENT_COMPLETED, {})
                    sequence += 1
                    terminated = True
                elif event.type == STREAM_FAILED:
                    usage = event.usage or usage
                    status = CHAT_MESSAGE_FAILED
                    error_code = _provider_error_code(event.error)
                    yield self._event(
                        plan,
                        sequence,
                        CHAT_EVENT_FAILED,
                        {"error_code": error_code, "message": _provider_error_message(event.error)},
                    )
                    sequence += 1
                    terminated = True
                elif event.type == STREAM_CANCELLED:
                    status = CHAT_MESSAGE_CANCELLED
                    yield self._event(plan, sequence, CHAT_EVENT_CANCELLED, {})
                    sequence += 1
                    terminated = True
        except asyncio.CancelledError:
            status = CHAT_MESSAGE_CANCELLED
            raise
        except AppError as exc:
            status = CHAT_MESSAGE_FAILED
            error_code = getattr(exc, "code", "MODEL_CALL_FAILED")
            yield self._event(
                plan,
                sequence,
                CHAT_EVENT_FAILED,
                {"error_code": error_code, "message": str(exc)},
            )
            sequence += 1
        finally:
            if stream is not None:
                with contextlib.suppress(Exception):
                    await stream.aclose()
            # 客户端断线时生成器会被关闭，此时尚未产出终止事件：
            # 按取消落库，避免把半截内容误标为 COMPLETED。
            final_status = status
            if not terminated and final_status == CHAT_MESSAGE_COMPLETED:
                final_status = CHAT_MESSAGE_CANCELLED
            await self._finalize(
                plan,
                content="".join(buffer),
                status=final_status,
                usage=usage,
                error_code=error_code,
            )
            self._release(plan)

    async def cancel(self, session_id: str, *, project_id: str, client_id: str | None) -> bool:
        async with self._database.session() as session:
            entity = await ChatSessionRepository(session).get(session_id)
        if entity is None or entity.project_id != project_id:
            raise NotFoundError("会话不存在", details={"session_id": session_id})
        if client_id is not None and entity.client_id != client_id:
            raise NotFoundError("会话不属于当前客户端", details={"session_id": session_id})
        event = self._cancel_events.get(session_id)
        if event is not None and not event.is_set():
            event.set()
            return True
        await self._cancel_stale_turn(session_id)
        return False

    # ---- 内部 ----

    async def _replay_if_duplicate(
        self, session_id: str, client_message_id: str
    ) -> ChatTurnPlan | None:
        async with self._database.session() as session:
            repository = ChatMessageRepository(session)
            existing = await repository.get_by_client_message_id(session_id, client_message_id)
            if existing is None:
                return None
            assistant = (
                await repository.get_by_turn(session_id, existing.turn_id)
                if existing.turn_id
                else None
            )
            session_entity = await ChatSessionRepository(session).get(session_id)
        if assistant is None or session_entity is None:
            return None
        if assistant.status in (CHAT_MESSAGE_STREAMING, "PENDING"):
            raise ResourceLockConflict(
                "该消息正在生成中，请稍后重试", details={"session_id": session_id}
            )
        usage = _load_json(assistant.usage_json)
        return ChatTurnPlan(
            session=_session_view(session_entity),
            assistant_message_id=assistant.message_id,
            replay_content=assistant.content,
            replay_usage=usage,
            replay_status=assistant.status,
            replay_error_code=assistant.error_code,
        )

    async def _stream_replay(self, plan: ChatTurnPlan) -> AsyncIterator[ChatStreamEvent]:
        sequence = 0
        yield self._event(
            plan, sequence, CHAT_EVENT_STARTED, {"message_id": plan.assistant_message_id}
        )
        sequence += 1
        if plan.replay_status == CHAT_MESSAGE_COMPLETED:
            if plan.replay_content:
                yield self._event(plan, sequence, CHAT_EVENT_DELTA, {"delta": plan.replay_content})
                sequence += 1
            if plan.replay_usage is not None:
                yield self._event(plan, sequence, CHAT_EVENT_USAGE, plan.replay_usage)
                sequence += 1
            yield self._event(plan, sequence, CHAT_EVENT_COMPLETED, {})
        elif plan.replay_status == CHAT_MESSAGE_CANCELLED:
            yield self._event(plan, sequence, CHAT_EVENT_CANCELLED, {})
        else:
            yield self._event(
                plan,
                sequence,
                CHAT_EVENT_FAILED,
                {
                    "error_code": plan.replay_error_code or "MODEL_CALL_FAILED",
                    "message": plan.replay_content or "上一轮生成失败",
                },
            )

    async def _next_or_cancel(self, stream: AsyncIterator[StreamEvent], cancel_event):
        if cancel_event is None:
            try:
                return await stream.__anext__()
            except StopAsyncIteration:
                return _DONE
        # 临时任务必须登记：取消后在预算内收敛，且不留下失管 pending Future；
        # 走 spawn 入口以遵守关闭门控封口，Dispose 期间不得再创建访问数据库的任务。
        next_task = spawn_unmanaged_task(stream.__anext__(), name="chat-stream-next")
        cancel_task = spawn_unmanaged_task(cancel_event.wait(), name="chat-stream-cancel-wait")
        try:
            done, _ = await asyncio.wait(
                {next_task, cancel_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if cancel_task in done:
                next_task.cancel()
                await _settle_stream_tasks(next_task)
                with contextlib.suppress(BaseException):
                    await stream.aclose()
                return _CANCELLED
            cancel_task.cancel()
            await _settle_stream_tasks(cancel_task)
            try:
                return next_task.result()
            except StopAsyncIteration:
                return _DONE
        finally:
            await _settle_stream_tasks(next_task, cancel_task)

    async def _finalize(
        self,
        plan: ChatTurnPlan,
        *,
        content: str,
        status: str,
        usage: ModelUsage | None,
        error_code: str | None,
    ) -> None:
        now = self._clock()
        usage_json = (
            json.dumps(_usage_payload(usage, plan.price), ensure_ascii=False) if usage else None
        )
        async with self._database.session() as session, transaction(session):
            assistant = await session.get(ChatMessageModel, plan.assistant_message_id)
            if assistant is not None:
                assistant.content = content
                assistant.status = status
                assistant.usage_json = usage_json
                assistant.error_code = error_code
                assistant.updated_at = now
            session_entity = await ChatSessionRepository(session).get(plan.session.session_id)
            if session_entity is not None:
                session_entity.active_turn_id = None
                session_entity.updated_at = now
        if self._cancel_events.get(plan.session.session_id) is plan.cancel_event:
            self._cancel_events.pop(plan.session.session_id, None)

    def _release(self, plan: ChatTurnPlan) -> None:
        if plan.lock is not None and plan.lock.locked():
            plan.lock.release()

    async def _cancel_stale_turn(self, session_id: str) -> None:
        now = self._clock()
        async with self._database.session() as session, transaction(session):
            session_entity = await ChatSessionRepository(session).get(session_id)
            if session_entity is None or not session_entity.active_turn_id:
                return
            assistant = await ChatMessageRepository(session).get_by_turn(
                session_id, session_entity.active_turn_id
            )
            if assistant is not None and assistant.status == CHAT_MESSAGE_STREAMING:
                assistant.status = CHAT_MESSAGE_CANCELLED
                assistant.updated_at = now
            session_entity.active_turn_id = None
            session_entity.updated_at = now

    async def _mark_expired(self, session_id: str) -> None:
        now = self._clock()
        async with self._database.session() as session, transaction(session):
            entity = await ChatSessionRepository(session).get(session_id)
            if entity is not None:
                entity.status = CHAT_SESSION_EXPIRED
                entity.updated_at = now

    async def _model_price(self, model_id: str) -> PriceView | None:
        try:
            model = await self._registry.get_model(model_id)
        except Exception:  # noqa: BLE001 - 价格缺失不影响生成，仅影响费用展示
            return None
        return model.price

    async def _system_instructions(
        self, session: ChatSessionView, referenced_files: Sequence[str]
    ) -> str:
        parts = [await self._prompt_text()]
        if referenced_files:
            parts.append("引用文件: " + ", ".join(referenced_files))
        context_text = await self._context_text(session)
        if context_text:
            parts.append("项目上下文:\n" + context_text)
        return "\n\n".join(parts)

    async def _prompt_text(self) -> str:
        if self._prompts is None:
            return DEFAULT_SYSTEM_PROMPT
        try:
            view = await self._prompts.get_active(self._system_prompt_name)
        except NotFoundError:
            return DEFAULT_SYSTEM_PROMPT
        return view.content or DEFAULT_SYSTEM_PROMPT

    async def _context_text(self, session: ChatSessionView) -> str:
        if self._contexts is None:
            return ""
        try:
            result = await self._contexts.assemble(
                ContextAssemblyRequest(project_id=session.project_id, context_profile="CODING")
            )
        except Exception:  # noqa: BLE001 - 上下文缺失不阻断对话
            return ""
        payload = [
            {"layer": layer.layer, "content": dict(layer.content)} for layer in result.layers
        ]
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return text[: self._context_max_chars]

    def _event(
        self, plan: ChatTurnPlan, sequence: int, event_type: str, payload: dict[str, Any]
    ) -> ChatStreamEvent:
        return make_event(
            session_id=plan.session.session_id,
            message_id=plan.assistant_message_id,
            sequence=sequence,
            event_type=event_type,
            payload=payload,
            timestamp=self._clock(),
        )


def _session_view(entity: ChatSessionModel) -> ChatSessionView:
    return ChatSessionView(
        session_id=entity.session_id,
        project_id=entity.project_id,
        client_id=entity.client_id,
        title=entity.title,
        status=entity.status,
        model=entity.model_key,
        created_at=ensure_utc(entity.created_at),
        updated_at=ensure_utc(entity.updated_at),
        expires_at=ensure_utc(entity.expires_at),
        message_count=int(entity.message_count or 0),
    )


def _message_view(entity: ChatMessageModel) -> ChatMessageView:
    return ChatMessageView(
        message_id=entity.message_id,
        session_id=entity.session_id,
        role=entity.role,
        content=entity.content or "",
        status=entity.status,
        created_at=ensure_utc(entity.created_at),
        referenced_files=tuple(json.loads(entity.referenced_files_json or "[]")),
        tool_calls=tuple(json.loads(entity.tool_calls_json) if entity.tool_calls_json else ()),
        usage=_load_json(entity.usage_json),
        error_code=entity.error_code,
    )


def _history_messages(rows: Sequence[ChatMessageModel]) -> list[ModelMessage]:
    messages: list[ModelMessage] = []
    for row in rows:
        text = row.content or ""
        if not text:
            continue
        if row.role == CHAT_ROLE_USER:
            messages.append(ModelMessage(role=MESSAGE_USER, content=(TextPart(text=text),)))
        elif row.role == CHAT_ROLE_ASSISTANT:
            messages.append(ModelMessage(role=MESSAGE_ASSISTANT, content=(TextPart(text=text),)))
    return messages


def _usage_payload(usage: ModelUsage, price: PriceView | None) -> dict[str, Any]:
    input_tokens = usage.input_tokens or 0
    output_tokens = usage.output_tokens or 0
    total_tokens = usage.total_tokens or (input_tokens + output_tokens)
    estimated = 0.0
    if price is not None:
        breakdown = calculate_cost(usage, price)
        total = Decimal(0)
        for part in (
            breakdown.input_cost,
            breakdown.output_cost,
            breakdown.cached_input_cost,
            breakdown.additional_cost,
        ):
            if part is not None:
                total += part
        estimated = float(total)
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "estimated_cost": estimated,
    }


def _provider_error_code(error: Any) -> str:
    category = getattr(error, "category", None)
    value = getattr(category, "value", None) or str(category or "unknown")
    text = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").upper()
    return f"MODEL_{text or 'UNKNOWN'}"


def _provider_error_message(error: Any) -> str:
    message = getattr(error, "message", None)
    return str(message or "模型调用失败")


def _load_json(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, dict) else None


def _new_id(prefix: str) -> str:
    return prefix + uuid4().hex[:12]


def format_session(view: ChatSessionView) -> dict[str, Any]:
    return {
        "session_id": view.session_id,
        "project_id": view.project_id,
        "client_id": view.client_id,
        "title": view.title,
        "status": view.status,
        "model": view.model,
        "created_at": isoformat(view.created_at),
        "updated_at": isoformat(view.updated_at),
        "expires_at": isoformat(view.expires_at),
        "message_count": view.message_count,
    }


def format_message(view: ChatMessageView) -> dict[str, Any]:
    return {
        "message_id": view.message_id,
        "session_id": view.session_id,
        "role": view.role,
        "content": view.content,
        "status": view.status,
        "created_at": isoformat(view.created_at),
        "referenced_files": list(view.referenced_files),
        "tool_calls": list(view.tool_calls),
        "usage": view.usage,
        "error_code": view.error_code,
    }


async def _settle_stream_tasks(*tasks: asyncio.Future[Any]) -> None:
    """取消并限时等待流式迭代临时任务结束，避免遗留失管 pending Future。

    当前协程被外部取消时，先对已取消的临时任务做一次有界等待，再把
    ``CancelledError`` 继续向上传播。
    """

    pending = [task for task in tasks if not task.done()]
    for task in pending:
        task.cancel()
    if not pending:
        return
    cancelled = False
    try:
        done, still = await asyncio.wait(pending, timeout=_STREAM_TEMP_TASK_TIMEOUT)
    except asyncio.CancelledError:
        cancelled = True
        try:
            done, still = await asyncio.wait(pending, timeout=_STREAM_TEMP_TASK_TIMEOUT)
        except asyncio.CancelledError:
            done, still = set(), set(pending)
    if done:
        await asyncio.gather(*done, return_exceptions=True)
    for task in still:
        logger.warning(
            "chat stream temp task did not settle within %.2fs: %s",
            _STREAM_TEMP_TASK_TIMEOUT,
            task.get_name(),
        )
    if cancelled:
        raise asyncio.CancelledError()

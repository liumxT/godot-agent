"""聊天轮次驱动的单 Agent 执行闭环（P5）。

职责：

- 把一条聊天消息转换为 Task + Attempt + Agent Instance，交给既有执行循环；
- 轮询 Agent 事件并翻译为 ``chat.tool_call`` / ``chat.approval_required`` 等聊天事件；
- 在执行 R2 写入时创建 ChangeSet 审批单、在 R3 执行时创建工具审批单；
- 支持「允许一次 / 允许本会话同类 / 拒绝」，超时按拒绝处理；
- 写入 ``.gd`` / ``.tscn`` / ``.tres`` 后做轻量结构校验，失败回退到写入前内容；
- 断线后仅在 WAITING_APPROVAL 且审批已通过时按 Checkpoint 重放动作，避免重复执行。
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
from collections.abc import AsyncIterator, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from logging import getLogger
from pathlib import Path
from typing import Any
from uuid import uuid4

from core.errors import AgentStateInvalid, AppError, NotFoundError, ValidationFailed
from core.security.tokens import utcnow
from core.tasks import BackgroundTaskManager, spawn_unmanaged_task
from infrastructure.database.service import DatabaseService
from infrastructure.database.transaction import transaction
from modules.agent_runtime.checkpoint import CheckpointService
from modules.agent_runtime.events import AgentEventService, AgentEventView, format_event
from modules.agent_runtime.execution import AgentExecutionService
from modules.agent_runtime.generic import GenericAgentService
from modules.agent_runtime.instance import AgentInstanceService, InstanceView
from modules.agent_runtime.lifecycle import AgentLifecycleService
from modules.agent_runtime.loop import AgentExecutionLoop
from modules.agent_runtime.models import (
    EVENT_PROGRESS,
    EVENT_TOOL_REQUEST_COMPLETED,
    EVENT_TOOL_REQUEST_STARTED,
    INSTANCE_PAUSED,
    INSTANCE_PAUSING,
    INSTANCE_RUNNING,
    INSTANCE_STOPPING,
    INSTANCE_WAITING_APPROVAL,
    INSTANCE_WAITING_INPUT,
)
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.tool_binding import AgentToolBindingService
from modules.approval.models import (
    APPROVAL_APPROVED,
    APPROVAL_CANCELLED,
    APPROVAL_EXPIRED,
    APPROVAL_PENDING,
    APPROVAL_REJECTED,
    APPROVAL_TYPE_USER_ACCEPTANCE,
    TARGET_CHANGESET_HASH,
    TARGET_RESOURCE_SCOPE,
    TARGET_TOOL_REQUEST,
)
from modules.approval.service import ApprovalService, ApprovalView
from modules.changeset.service import ChangeSetService
from modules.chat.models import (
    CHAT_MESSAGE_CANCELLED,
    CHAT_MESSAGE_COMPLETED,
    CHAT_MESSAGE_FAILED,
    ChatAgentRunModel,
)
from modules.chat.repository import ChatAgentRunRepository
from modules.chat.service import ChatService, ChatTurnPlan
from modules.chat.streaming import (
    CHAT_EVENT_APPROVAL_REQUIRED,
    CHAT_EVENT_CANCELLED,
    CHAT_EVENT_COMPLETED,
    CHAT_EVENT_DELTA,
    CHAT_EVENT_FAILED,
    CHAT_EVENT_STARTED,
    CHAT_EVENT_TOOL_CALL,
    CHAT_EVENT_USAGE,
    make_event,
)
from modules.project_registry.service import ProjectRegistryService
from modules.task.service import AttemptService, TaskService
from modules.tool.approval import ToolApprovalGate, ToolApprovalScope
from modules.tool.policy_sensitive import SensitivePolicy
from modules.tool.registry import ToolView
from modules.tool.risk import RiskAssessment
from modules.tool.sandbox import PathSandbox, SandboxViolation
from modules.tool.text_resource import TEXT_RESOURCE_SUFFIXES, validate_godot_text

__all__ = ["ChatAgentRunPlan", "ChatAgentRunner"]

logger = getLogger(__name__)

DECISION_APPROVE_ONCE = "APPROVE_ONCE"
DECISION_APPROVE_SESSION = "APPROVE_SESSION"
DECISION_REJECT = "REJECT"
APPROVAL_DECISIONS = frozenset({DECISION_APPROVE_ONCE, DECISION_APPROVE_SESSION, DECISION_REJECT})

_KIND_TOOL = "tool"
_KIND_CHANGESET = "changeset"

_WRITE_TOOLS = frozenset({"file.create", "file.write", "file.patch"})

APPROVAL_MODE_STRICT = "strict"
APPROVAL_MODE_BALANCED = "balanced"
APPROVAL_MODE_TRUSTED = "trusted"
_MAX_AUTO_WRITE_BYTES = 256 * 1024
_DELETE_PREVIEW_MAX_BYTES = 256 * 1024
# 审批准备阶段发现参数/目标无效时，最多连续回灌给模型纠正的次数。
_MAX_APPROVAL_PREPARE_FAILURES = 3
# 审批单 TTL 比等待窗口多留缓冲：用户恰好在最后一秒点击时，
# 服务端不应先于本地等待判定为过期而返回 409。
_APPROVAL_TTL_SLACK_SECONDS = 30
# 流清理的有界预算：与 run_registry.cancel 的默认等待一致，不新增全局 Shutdown 预算。
STREAM_TASK_SETTLE_TIMEOUT = 2.0


def _mode_auto_approves(mode: str, tool: ToolView, assessment: RiskAssessment) -> bool:
    """按审批模式判断是否跳过人工确认。

    strict 永远返回 False；balanced 仅放行普通写入与白名单命令；
    trusted 放行全部非敏感、非强审批动作。敏感文件与体积限制由调用方校验。
    """

    if assessment.strong_approval_required:
        return False
    if mode == APPROVAL_MODE_TRUSTED:
        return True
    if mode != APPROVAL_MODE_BALANCED:
        return False
    # 删除不可逆，balanced 模式也必须逐次人工确认。
    if tool.name == "file.delete":
        return False
    if assessment.approval_required:
        return tool.name == "project.run_command"
    return tool.name in _WRITE_TOOLS or assessment.changeset_required


@dataclass(frozen=True, slots=True)
class ChatAgentRunPlan:
    session_id: str
    project_id: str
    client_id: str | None
    instance_id: str
    task_id: str
    attempt_id: str
    max_tokens: int | None = None
    max_cost: float | None = None


@dataclass
class _ApprovalOutcome:
    decision: str = "PENDING"
    kind: str = ""
    approval_id: str | None = None
    changeset_id: str | None = None
    auto: bool = False
    # 是否已向客户端展示过可点击的审批卡片（决定收尾文案与错误码）。
    surfaced: bool = False


@dataclass
class _WriteSnapshot:
    relative_path: str
    previous: str | None
    tool_id: str


@dataclass
class _StreamState:
    sequence: int = 0
    transcript: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    status: str = CHAT_MESSAGE_FAILED
    error_code: str | None = None
    final_reason: str | None = None
    answer: str | None = None


class ChatAgentRunner:
    def __init__(
        self,
        *,
        chat: ChatService,
        projects: ProjectRegistryService,
        tasks: TaskService,
        attempts: AttemptService,
        generic: GenericAgentService,
        instances: AgentInstanceService,
        lifecycle: AgentLifecycleService,
        executions: AgentExecutionService,
        loop: AgentExecutionLoop,
        events: AgentEventService,
        checkpoints: CheckpointService,
        tools: AgentToolBindingService,
        approvals: ToolApprovalGate,
        approval_service: ApprovalService,
        changesets: ChangeSetService,
        database: DatabaseService,
        run_registry: AgentInstanceRunRegistry | None = None,
        task_manager: BackgroundTaskManager | None = None,
        sensitive: SensitivePolicy | None = None,
        approval_timeout_seconds: int = 300,
        approval_mode: str = APPROVAL_MODE_STRICT,
        poll_interval: float = 0.1,
        clock: Any = utcnow,
    ) -> None:
        self._chat = chat
        self._projects = projects
        self._tasks = tasks
        self._attempts = attempts
        self._generic = generic
        self._instances = instances
        self._lifecycle = lifecycle
        self._executions = executions
        self._loop = loop
        self._events = events
        self._checkpoints = checkpoints
        self._tools = tools
        self._approvals = approvals
        self._approval_service = approval_service
        self._changesets = changesets
        self._database = database
        self._run_registry = run_registry
        self._task_manager = task_manager
        self._sensitive = sensitive or SensitivePolicy()
        self._approval_timeout = max(5, int(approval_timeout_seconds))
        self._approval_mode = (
            approval_mode
            if approval_mode
            in {
                APPROVAL_MODE_STRICT,
                APPROVAL_MODE_BALANCED,
                APPROVAL_MODE_TRUSTED,
            }
            else APPROVAL_MODE_STRICT
        )
        self._poll_interval = max(0.02, float(poll_interval))
        self._clock = clock
        self._session_grants: dict[str, set[str]] = {}
        self._approval_tool_ids: dict[str, str] = {}
        self._write_snapshots: dict[str, _WriteSnapshot] = {}
        self._prepare_failures: dict[str, int] = {}
        self._usage: dict[str, dict[str, Any]] = {}

    # ---- 准备执行 ----

    async def prepare(
        self,
        plan: ChatTurnPlan,
        *,
        content: str,
        budget: Mapping[str, Any] | None,
        auth_session_id: str,
        client_id: str,
    ) -> ChatAgentRunPlan:
        max_tokens = _positive_int(budget.get("max_tokens")) if budget else None
        max_cost = _positive_float(budget.get("max_cost")) if budget else None
        definition = await self._generic.ensure()
        session = plan.session
        description = content.strip()
        previous = await self._latest_run_link(session.session_id)
        if previous is not None:
            prefix = await self._continuation_prefix(previous)
            if prefix:
                description = f"{prefix}\n\n用户补充信息：{content.strip()}"
        task = await self._tasks.create(
            project_id=session.project_id,
            title=content.strip()[:80] or "聊天任务",
            description=description,
            created_by=client_id,
            actor_type="USER",
            actor_id=client_id,
        )
        attempt = await self._attempts.create(task.task_id, actor_id=client_id)
        instance = await self._instances.create_for_attempt(
            definition_id=definition.definition_id,
            task_id=task.task_id,
            attempt_id=attempt.attempt_id,
            session_id=auth_session_id,
            client_id=client_id,
        )
        await self._link_instance(
            session_id=session.session_id,
            instance_id=instance.instance_id,
            task_id=task.task_id,
            attempt_id=attempt.attempt_id,
            max_tokens=max_tokens,
            max_cost=max_cost,
        )
        return ChatAgentRunPlan(
            session_id=session.session_id,
            project_id=session.project_id,
            client_id=client_id,
            instance_id=instance.instance_id,
            task_id=task.task_id,
            attempt_id=attempt.attempt_id,
            max_tokens=max_tokens,
            max_cost=max_cost,
        )

    # ---- 执行流 ----

    def _spawn_loop(self, instance_id: str, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """持有实例运行权后启动内联循环；未取得认领时以失败任务交给流统一处理。"""

        registry = self._run_registry
        token: object | None = None
        if registry is not None:
            token = registry.try_claim(instance_id)
            if token is None:
                coro.close()
                return self._failed_task(
                    AgentStateInvalid(
                        "该 Agent 实例正在其他路径执行",
                        details={"instance_id": instance_id, "reason": "AGENT_INSTANCE_BUSY"},
                    ),
                    instance_id,
                )
        wrapped = self._release_after(instance_id, token, coro)
        name = f"chat-agent-loop-{instance_id}"
        try:
            if self._task_manager is not None:
                return self._task_manager.create(wrapped, name=name)
            # 无托管器路径同样登记裸任务，保证关闭门控可观测且 Dispose 期间被拒绝。
            return spawn_unmanaged_task(wrapped, name=name)
        except BaseException:
            # 内层 coroutine 可能尚未启动，必须一并关闭，避免未销毁的协程泄漏。
            wrapped.close()
            coro.close()
            if registry is not None and token is not None:
                registry.release(instance_id, token)
            raise

    def _failed_task(self, exc: BaseException, instance_id: str) -> asyncio.Task[Any]:
        """把认领冲突转为失败任务，沿用 Chat 流的既有错误事件语义。"""

        async def fail() -> Any:
            raise exc

        name = f"chat-agent-loop-failed-{instance_id}"
        if self._task_manager is not None:
            return self._task_manager.create(fail(), name=name)
        return spawn_unmanaged_task(fail(), name=name)

    async def _run_with_claim(self, instance_id: str, coro: Coroutine[Any, Any, Any]) -> Any:
        """同步等待的内联执行同样必须先认领运行权。"""

        registry = self._run_registry
        token: object | None = None
        if registry is not None:
            token = registry.try_claim(instance_id)
            if token is None:
                coro.close()
                raise AgentStateInvalid(
                    "该 Agent 实例正在其他路径执行",
                    details={"instance_id": instance_id, "reason": "AGENT_INSTANCE_BUSY"},
                )
        return await self._release_after(instance_id, token, coro)

    async def _release_after(
        self, instance_id: str, token: object | None, coro: Coroutine[Any, Any, Any]
    ) -> Any:
        try:
            return await coro
        finally:
            if self._run_registry is not None and token is not None:
                self._run_registry.release(instance_id, token)

    async def stream(self, plan: ChatTurnPlan, run: ChatAgentRunPlan) -> AsyncIterator[Any]:
        state = _StreamState()
        yield self._event(plan, state, CHAT_EVENT_STARTED, {"mode": "agent"})

        loop_task: asyncio.Task[Any] | None = None
        last_sequence = 0
        try:
            try:
                loop_task = self._spawn_loop(
                    run.instance_id,
                    self._loop.run(run.instance_id, budget_override=self._budget_override(run)),
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # 启动失败必须收敛为终态事件
                # manager 已关闭或关闭门控拒绝创建：认领已在 _spawn_loop 内释放，
                # 这里把回合收敛为明确的失败终态，不能停留在非终态。
                logger.exception("agent stream start failed instance_id=%s", run.instance_id)
                state.status = CHAT_MESSAGE_FAILED
                state.error_code = "AGENT_STREAM_START_FAILED"
                state.transcript.append("执行未能启动。")
                async for item in self._terminal(
                    plan, run, state, CHAT_EVENT_FAILED, state.error_code
                ):
                    yield item
                return
            while True:
                for event in await self._events.list_after(
                    run.instance_id, after_sequence=last_sequence
                ):
                    last_sequence = event.sequence_number
                    async for translated in self._translate(plan, run, event, state):
                        yield translated

                if plan.cancel_event is not None and plan.cancel_event.is_set():
                    await self._cancel_run(run)
                    if not loop_task.done():
                        loop_task.cancel()
                        await _swallow(loop_task)
                    state.status = CHAT_MESSAGE_CANCELLED
                    state.transcript.append("执行已取消。")
                    yield self._event(
                        plan, state, CHAT_EVENT_CANCELLED, {"reason": "USER_CANCELLED"}
                    )
                    break

                if loop_task.done():
                    try:
                        result = await loop_task
                    except AppError as exc:
                        state.status = CHAT_MESSAGE_FAILED
                        state.error_code = exc.code
                        state.transcript.append(f"执行失败：{exc.message}")
                        async for item in self._terminal(
                            plan, run, state, CHAT_EVENT_FAILED, exc.code
                        ):
                            yield item
                        break
                    await self._collect_usage(run)
                    exceeded = await self._budget_exceeded(run)
                    if exceeded:
                        await self._safe_stop(run.instance_id, "BUDGET_EXCEEDED")
                        # 额度用尽属于正常停止而非执行失败：用 CANCELLED 状态，
                        # 避免聊天窗口把它渲染成红色错误。
                        state.status = CHAT_MESSAGE_CANCELLED
                        state.error_code = "BUDGET_EXCEEDED"
                        state.transcript.append("达到本轮额度上限，已停止执行。")
                        yield self._event(
                            plan,
                            state,
                            CHAT_EVENT_DELTA,
                            {"delta": state.transcript[-1] + "\n"},
                        )
                        async for item in self._terminal(
                            plan, run, state, CHAT_EVENT_CANCELLED, "BUDGET_EXCEEDED"
                        ):
                            yield item
                        break
                    if result.status == "WAITING_APPROVAL":
                        if result.reason in {"TOKEN_CHECKPOINT", "AGENT_REQUESTED_APPROVAL"}:
                            # 这两类等待没有具体待执行动作，必须由这里创建审批单
                            # 并展示真实 approval_id；否则客户端会拿到空审批卡片。
                            is_token = result.reason == "TOKEN_CHECKPOINT"
                            approval = await self._approval_service.create(
                                project_id=run.project_id,
                                target_type=TARGET_RESOURCE_SCOPE,
                                target_id=run.instance_id,
                                target_hash=(
                                    f"token-checkpoint:{run.instance_id}:{state.sequence}"
                                    if is_token
                                    else f"agent-approval:{run.instance_id}:{state.sequence}"
                                ),
                                approval_type=APPROVAL_TYPE_USER_ACCEPTANCE,
                                task_id=run.task_id,
                                attempt_id=run.attempt_id,
                                requested_by=plan.session.client_id or "user",
                                ttl_seconds=self._approval_timeout + _APPROVAL_TTL_SLACK_SECONDS,
                            )
                            usage = self._usage_payload(run)
                            tokens = int(usage.get("total_tokens") or 0)
                            if is_token:
                                summary = (
                                    f"已累计使用约 {tokens} tokens，是否继续执行？"
                                    if tokens
                                    else "已累计使用较多 tokens，是否继续执行？"
                                )
                            else:
                                summary = "Agent 请求你确认后继续执行。"
                            state.transcript.append(f"等待确认：{summary}")
                            yield self._event(
                                plan,
                                state,
                                CHAT_EVENT_APPROVAL_REQUIRED,
                                {
                                    "approval_id": approval.approval_id,
                                    "kind": "token" if is_token else "agent",
                                    "tool_id": (
                                        "token.checkpoint" if is_token else "agent.approval"
                                    ),
                                    "tool_name": (
                                        "token.checkpoint" if is_token else "agent.approval"
                                    ),
                                    "risk_level": "low",
                                    "target_path": "",
                                    "summary": summary,
                                    "input": {},
                                    "diff_preview": "",
                                    "sensitive": False,
                                    "default_decision": DECISION_APPROVE_ONCE,
                                    "options": [DECISION_APPROVE_ONCE, DECISION_REJECT],
                                    "expires_at": (
                                        approval.expires_at.isoformat()
                                        if approval.expires_at
                                        else None
                                    ),
                                },
                            )
                            decision = await self._await_decision(plan, approval.approval_id)
                            if decision != "APPROVED":
                                stop_reason = (
                                    "TOKEN_CHECKPOINT_REJECTED"
                                    if is_token
                                    else "AGENT_APPROVAL_REJECTED"
                                )
                                await self._safe_stop(run.instance_id, stop_reason)
                                state.status = CHAT_MESSAGE_CANCELLED
                                state.transcript.append("已按你的选择停止执行。")
                                yield self._event(
                                    plan,
                                    state,
                                    CHAT_EVENT_CANCELLED,
                                    {"reason": stop_reason},
                                )
                                break
                            await self._lifecycle.transition(run.instance_id, INSTANCE_RUNNING)
                            loop_task = self._spawn_loop(
                                run.instance_id,
                                self._loop.run(
                                    run.instance_id,
                                    budget_override=self._budget_override(run),
                                    resume_pending=True,
                                ),
                            )
                            continue
                        outcome = _ApprovalOutcome()
                        try:
                            async for item in self._handle_approval(plan, run, state, outcome):
                                yield item
                        except AppError as exc:
                            attempts = self._prepare_failures.get(run.instance_id, 0) + 1
                            if (
                                exc.code == "INVALID_REQUEST"
                                and attempts < _MAX_APPROVAL_PREPARE_FAILURES
                            ):
                                # 参数/目标无效（路径为空、目标不存在、补丁不匹配等）
                                # 属于模型可纠正错误：回灌失败信息后继续，而不是终止整轮。
                                self._prepare_failures[run.instance_id] = attempts
                                logger.warning(
                                    "approval_prepare_failed instance_id=%s attempt=%s message=%s",
                                    run.instance_id,
                                    attempts,
                                    exc.message,
                                )
                                await self._lifecycle.transition(run.instance_id, INSTANCE_RUNNING)
                                loop_task = self._spawn_loop(
                                    run.instance_id,
                                    self._loop.run(
                                        run.instance_id,
                                        budget_override=self._budget_override(run),
                                        pending_error={
                                            "code": exc.code,
                                            "message": exc.message,
                                        },
                                    ),
                                )
                                continue
                            # 重试仍不合法才终止，并转成可读的失败事件。
                            await self._safe_stop(run.instance_id, "APPROVAL_PREPARE_FAILED")
                            state.status = CHAT_MESSAGE_FAILED
                            state.error_code = exc.code
                            state.transcript.append(f"执行失败：{exc.message}")
                            async for item in self._terminal(
                                plan, run, state, CHAT_EVENT_FAILED, exc.code
                            ):
                                yield item
                            break
                        self._prepare_failures.pop(run.instance_id, None)
                        if outcome.decision == "CANCELLED":
                            state.status = CHAT_MESSAGE_CANCELLED
                            state.transcript.append("执行已取消，没有写入项目文件。")
                            yield self._event(
                                plan, state, CHAT_EVENT_CANCELLED, {"reason": "USER_CANCELLED"}
                            )
                            break
                        if outcome.decision != "APPROVED":
                            state.status = CHAT_MESSAGE_CANCELLED
                            if not outcome.surfaced:
                                # 没有展示过审批卡片（缺少待审批动作）：
                                # 说明已写入 transcript，这里只补状态与错误码。
                                state.error_code = "APPROVAL_UNAVAILABLE"
                            else:
                                # 用户拒绝/审批超时是用户的决定，不是执行失败：
                                # 用 CANCELLED 状态收尾，并保留可读原因。
                                state.error_code = (
                                    "APPROVAL_TIMEOUT"
                                    if outcome.decision == "TIMEOUT"
                                    else "APPROVAL_REJECTED"
                                )
                                if outcome.decision == "TIMEOUT":
                                    state.transcript.append(
                                        "审批超时（5 分钟内未确认），已取消本次写入。"
                                    )
                                else:
                                    state.transcript.append(
                                        "已按用户决定停止本次工具操作，没有写入项目文件。"
                                    )
                                yield self._event(
                                    plan,
                                    state,
                                    CHAT_EVENT_DELTA,
                                    {"delta": state.transcript[-1] + "\n"},
                                )
                            async for item in self._terminal(
                                plan, run, state, CHAT_EVENT_CANCELLED, state.error_code
                            ):
                                yield item
                            break
                        resume_kwargs: dict[str, Any] = {"resume_pending": True}
                        if outcome.kind == _KIND_CHANGESET:
                            resume_kwargs["changeset_id"] = outcome.changeset_id
                        else:
                            resume_kwargs["approval_id"] = outcome.approval_id
                        await self._lifecycle.transition(run.instance_id, INSTANCE_RUNNING)
                        loop_task = self._spawn_loop(
                            run.instance_id,
                            self._loop.run(
                                run.instance_id,
                                budget_override=self._budget_override(run),
                                **resume_kwargs,
                            ),
                        )
                        continue
                    if result.status == "WAITING_INPUT":
                        # 追问不是失败：把问题展示给用户并正常结束本轮，
                        # 用户可在下一条消息中补充信息后继续。
                        state.status = CHAT_MESSAGE_COMPLETED
                        question = (result.detail or "").strip()
                        line = (
                            f"需要你补充信息：{question}"
                            if question
                            else "Agent 正在等待你补充信息。"
                        )
                        state.transcript.append(line)
                        state.answer = line
                        yield self._event(plan, state, CHAT_EVENT_DELTA, {"delta": line + "\n"})
                        async for item in self._terminal(
                            plan, run, state, CHAT_EVENT_COMPLETED, None
                        ):
                            yield item
                        break
                    if result.status == "COMPLETED":
                        state.status = CHAT_MESSAGE_COMPLETED
                        state.final_reason = result.reason
                        summary = (result.reason or "").strip()
                        if summary and summary != "AGENT_COMPLETED":
                            # 最终结论也走增量下发，保证过程中已有分析文字时
                            # 用户仍能在气泡末尾看到总结。
                            yield self._event(
                                plan, state, CHAT_EVENT_DELTA, {"delta": summary + "\n"}
                            )
                        async for item in self._terminal(
                            plan, run, state, CHAT_EVENT_COMPLETED, None
                        ):
                            yield item
                        break
                    if result.status in {"STOPPED", INSTANCE_STOPPING}:
                        state.status = CHAT_MESSAGE_CANCELLED
                        state.transcript.append("执行已停止。")
                        yield self._event(
                            plan, state, CHAT_EVENT_CANCELLED, {"reason": result.reason}
                        )
                        break
                    if result.status in {INSTANCE_PAUSING, INSTANCE_PAUSED}:
                        # 预算 PAUSE 策略或用户暂停属于可恢复的停止，不是执行失败。
                        state.status = CHAT_MESSAGE_CANCELLED
                        state.error_code = result.reason or "AGENT_PAUSED"
                        state.transcript.append("执行已暂停，可稍后继续。")
                        yield self._event(
                            plan,
                            state,
                            CHAT_EVENT_DELTA,
                            {"delta": state.transcript[-1] + "\n"},
                        )
                        async for item in self._terminal(
                            plan, run, state, CHAT_EVENT_CANCELLED, state.error_code
                        ):
                            yield item
                        break
                    state.status = CHAT_MESSAGE_FAILED
                    state.error_code = result.reason or f"AGENT_{result.status}"
                    state.transcript.append(f"执行未完成：{state.error_code}")
                    async for item in self._terminal(
                        plan, run, state, CHAT_EVENT_FAILED, state.error_code
                    ):
                        yield item
                    break

                await asyncio.sleep(self._poll_interval)
        finally:
            self._prepare_failures.pop(run.instance_id, None)
            if loop_task is not None and not loop_task.done():
                loop_task.cancel()
                # 有界等待：顽固任务超时后保留引用（受管器/登记器仍可观测），
                # 不能把超时当成已结束。
                await _swallow(loop_task)
            if state.status == CHAT_MESSAGE_FAILED and state.error_code is None:
                state.status = CHAT_MESSAGE_CANCELLED
            content = self._render_content(state)
            if state.status == CHAT_MESSAGE_FAILED and not content:
                content = "执行中断。"
            try:
                # 收尾写库同样有界：任务若仍存活，不得无界执行 Agent Turn 收尾。
                await asyncio.wait_for(
                    self._chat.finalize_agent_turn(
                        plan,
                        content=content,
                        status=state.status,
                        tool_calls=state.tool_calls,
                        usage=self._usage_payload(run),
                        error_code=state.error_code,
                    ),
                    timeout=STREAM_TASK_SETTLE_TIMEOUT,
                )
            except TimeoutError:
                logger.error(
                    "chat turn finalize exceeded %.2fs: instance_id=%s",
                    STREAM_TASK_SETTLE_TIMEOUT,
                    run.instance_id,
                )
            self._write_snapshots.pop(run.instance_id, None)
            self._usage.pop(run.instance_id, None)

    # ---- 审批 ----

    async def decide(
        self,
        session_id: str,
        approval_id: str,
        *,
        decision: str,
        actor_id: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        if decision not in APPROVAL_DECISIONS:
            raise ValidationFailed("审批决策非法", details={"decision": decision})
        approval = await self._approval_service.get(approval_id)
        session = await self._chat.get_session(session_id)
        if approval.project_id != session.project_id:
            raise NotFoundError("审批不属于当前会话项目", details={"approval_id": approval_id})
        if decision == DECISION_REJECT:
            updated = await self._approval_service.reject(
                approval_id, actor_id=actor_id, reason=reason
            )
        else:
            updated = await self._approval_service.approve(
                approval_id, actor_id=actor_id, reason=reason
            )
            if decision == DECISION_APPROVE_SESSION:
                # ChangeSet 审批的 target_id 是变更集 ID，只有工具审批才是
                # ``tool_id@version``；统一用创建审批时登记的 tool_id 授权。
                tool_id = self._approval_tool_ids.get(approval_id)
                if tool_id is None and approval.target_type == TARGET_TOOL_REQUEST:
                    tool_id = approval.target_id.split("@", 1)[0]
                if tool_id:
                    self._session_grants.setdefault(session_id, set()).add(tool_id)
        self._approval_tool_ids.pop(approval_id, None)
        return {
            "approval_id": approval_id,
            "status": updated.status,
            "decision": decision,
            "grants": sorted(self._session_grants.get(session_id, set())),
        }

    # ---- 断线恢复（仅审批等待中的实例，避免重复执行） ----

    async def resume(self, session_id: str, *, project_id: str) -> dict[str, Any]:
        session = await self._chat.get_session(session_id)
        if session.project_id != project_id:
            raise NotFoundError("会话不存在", details={"session_id": session_id})
        link = await self._latest_run_link(session_id)
        if link is None:
            return {"resumed": False, "status": "NONE", "content": None}
        try:
            instance = await self._instances.get(link.instance_id)
        except AppError:
            return {"resumed": False, "status": "NONE", "content": None}
        if instance.project_id != project_id:
            return {"resumed": False, "status": "NONE", "content": None}
        if instance.status != INSTANCE_WAITING_APPROVAL:
            return {"resumed": False, "status": instance.status, "content": None}
        checkpoint = await self._latest_checkpoint(instance.instance_id)
        if not checkpoint or not checkpoint.get("tool_id"):
            return {"resumed": False, "status": instance.status, "content": None}
        pending = await self._latest_approval(instance.task_id, project_id, status=APPROVAL_PENDING)
        if pending is not None:
            # 断线时停留在审批等待中：不重放执行，只把审批重新推给前端。
            payload = await self._pending_approval_payload(instance, checkpoint, pending)
            return {
                "resumed": True,
                "status": INSTANCE_WAITING_APPROVAL,
                "content": None,
                "approval": payload,
            }
        approved = await self._latest_approval(instance.task_id, project_id)
        if approved is None or approved.status != APPROVAL_APPROVED:
            return {"resumed": False, "status": instance.status, "content": None}

        kwargs: dict[str, Any] = {"resume_pending": True}
        if approved.target_type == TARGET_CHANGESET_HASH:
            kwargs["changeset_id"] = approved.target_id
            snapshot = await self._prepare_write_snapshot(instance, checkpoint)
            if snapshot is not None:
                self._write_snapshots[instance.instance_id] = snapshot
        else:
            kwargs["approval_id"] = approved.approval_id
        await self._lifecycle.transition(instance.instance_id, INSTANCE_RUNNING)
        result = await self._run_with_claim(
            instance.instance_id,
            self._loop.run(
                instance.instance_id,
                budget_override=self._override_from_link(link),
                **kwargs,
            ),
        )
        await self._collect_usage_for(instance.instance_id)
        if result.status == "WAITING_APPROVAL":
            # 恢复执行后又产生新的审批：保持消息未终结，并把审批推给前端，
            # 由前端决定后再调用一次 /resume 继续执行。
            payload = None
            pending = await self._latest_approval(
                instance.task_id, project_id, status=APPROVAL_PENDING
            )
            if pending is not None:
                next_checkpoint = await self._latest_checkpoint(instance.instance_id)
                if next_checkpoint:
                    payload = await self._pending_approval_payload(
                        instance, next_checkpoint, pending
                    )
            return {
                "resumed": True,
                "status": result.status,
                "content": None,
                "approval": payload,
            }
        content = result.reason if result.status == "COMPLETED" else None
        assistant = await self._chat.latest_assistant_message(session_id)
        if assistant is not None:
            await self._chat.finalize_agent_turn(
                ChatTurnPlan(session=session, assistant_message_id=assistant.message_id),
                content=(assistant.content + "\n" + (content or "已恢复执行。")).strip(),
                status=CHAT_MESSAGE_COMPLETED
                if result.status == "COMPLETED"
                else CHAT_MESSAGE_FAILED,
                tool_calls=assistant.tool_calls,
                usage=None,
                error_code=None if result.status == "COMPLETED" else result.reason,
            )
        return {"resumed": True, "status": result.status, "content": content}

    # ---- 执行轨迹 ----

    async def list_runs(self, session_id: str, *, project_id: str) -> list[dict[str, Any]]:
        session = await self._chat.get_session(session_id)
        if session.project_id != project_id:
            raise NotFoundError("会话不存在", details={"session_id": session_id})
        async with self._database.session() as session:
            links = await ChatAgentRunRepository(session).list_for_session(session_id)
        instances: list[InstanceView] = []
        for link in links:
            try:
                item = await self._instances.get(link.instance_id)
            except AppError:
                continue
            if item.project_id == project_id:
                instances.append(item)
        instances.sort(key=lambda item: item.created_at)
        runs: list[dict[str, Any]] = []
        for instance in instances:
            execution = await self._executions.latest_for_instance(instance.instance_id)
            events = await self._events.list_after(
                instance.instance_id, after_sequence=0, limit=300
            )
            runs.append(
                {
                    "instance_id": instance.instance_id,
                    "task_id": instance.task_id,
                    "attempt_id": instance.attempt_id,
                    "status": instance.status,
                    "created_at": instance.created_at.isoformat(),
                    "execution": None
                    if execution is None
                    else {
                        "execution_id": execution.execution_id,
                        "status": execution.status,
                        "budget_usage": dict(execution.budget_usage),
                    },
                    "events": [format_event(event) for event in events],
                }
            )
        return runs

    # ---- 内部：事件翻译 ----

    async def _translate(
        self,
        plan: ChatTurnPlan,
        run: ChatAgentRunPlan,
        event: AgentEventView,
        state: _StreamState,
    ) -> AsyncIterator[Any]:
        if event.event_type == EVENT_PROGRESS:
            # 过程提示只进执行轨迹，不拼进回答气泡：工具调用已通过
            # chat.tool_call 展示在执行过程区，混进正文会变成一大段流水账。
            text = str((event.payload or {}).get("text") or "").strip()
            if not text:
                return
            state.transcript.append(text)
            return
        if event.event_type == EVENT_TOOL_REQUEST_STARTED:
            payload = event.payload
            tool_id = payload.get("tool_id")
            tool_name = payload.get("tool_name") or tool_id
            state.tool_calls.append(
                {
                    "tool_id": tool_id,
                    "tool_name": tool_name,
                    "status": "STARTED",
                    "execution_id": event.execution_id,
                    "sequence": event.sequence_number,
                }
            )
            yield self._event(
                plan,
                state,
                CHAT_EVENT_TOOL_CALL,
                {
                    "phase": "started",
                    "tool_id": tool_id,
                    "tool_name": tool_name,
                    "execution_id": event.execution_id,
                },
            )
            return
        if event.event_type == EVENT_TOOL_REQUEST_COMPLETED:
            payload = event.payload
            tool_id = payload.get("tool_id")
            status = str(payload.get("status") or "UNKNOWN")
            phase = "completed" if status == "SUCCEEDED" else "failed"
            for entry in reversed(state.tool_calls):
                if entry.get("tool_id") == tool_id and entry.get("status") == "STARTED":
                    entry["status"] = status
                    break
            yield self._event(
                plan,
                state,
                CHAT_EVENT_TOOL_CALL,
                {
                    "phase": phase,
                    "tool_id": tool_id,
                    "status": status,
                    "error": payload.get("error"),
                    "tool_execution_id": payload.get("tool_execution_id"),
                    "execution_id": event.execution_id,
                },
            )
            if status == "SUCCEEDED":
                async for item in self._verify_write(plan, run, tool_id, state):
                    yield item
            return

    async def _verify_write(
        self,
        plan: ChatTurnPlan,
        run: ChatAgentRunPlan,
        tool_id: str | None,
        state: _StreamState,
    ) -> AsyncIterator[Any]:
        snapshot = self._write_snapshots.get(run.instance_id)
        if snapshot is None or snapshot.tool_id != tool_id:
            return
        self._write_snapshots.pop(run.instance_id, None)
        if not snapshot.relative_path.endswith(TEXT_RESOURCE_SUFFIXES):
            return
        root = await self._project_root(run.project_id)
        sandbox = PathSandbox(root, sensitive=self._sensitive)
        try:
            target = sandbox.resolve(snapshot.relative_path)
        except AppError:
            return
        try:
            text = target.read_text(encoding="utf-8")
        except OSError:
            text = ""
        problem = validate_godot_text(text)
        if problem is None:
            state.transcript.append(f"写入校验通过：{snapshot.relative_path}")
            return
        self._restore(sandbox, snapshot)
        state.transcript.append(f"写入校验失败并已回退：{problem}")
        for entry in reversed(state.tool_calls):
            if entry.get("tool_id") == tool_id:
                entry["status"] = "ROLLED_BACK"
                break
        yield self._event(
            plan,
            state,
            CHAT_EVENT_TOOL_CALL,
            {
                "phase": "rolled_back",
                "tool_id": tool_id,
                "path": snapshot.relative_path,
                "error": problem,
            },
        )

    async def _handle_approval(
        self,
        plan: ChatTurnPlan,
        run: ChatAgentRunPlan,
        state: _StreamState,
        outcome: _ApprovalOutcome,
    ) -> AsyncIterator[Any]:
        checkpoint = await self._latest_checkpoint(run.instance_id)
        if not checkpoint or not checkpoint.get("tool_id"):
            # 没有可执行的待审批动作：不能发 approval_required（approval_id 为空会让
            # 客户端把 "<null>" 提交回来），只回灌可读说明并取消本轮。
            outcome.decision = "UNAVAILABLE"
            state.transcript.append("Agent 请求确认，但缺少可执行的待审批动作，已停止。")
            yield self._event(
                plan,
                state,
                CHAT_EVENT_DELTA,
                {"delta": state.transcript[-1] + "\n"},
            )
            return
        details, outcome = await self._prepare_approval(plan, run, checkpoint, outcome)
        if outcome.auto:
            # 自动放行必须显式标记为已批准，否则调用方会按“用户未批准”处理并终止执行。
            outcome.decision = "APPROVED"
            state.transcript.append(f"本会话已授权 {details.get('tool_name')}，自动放行。")
            yield self._event(
                plan,
                state,
                CHAT_EVENT_TOOL_CALL,
                {
                    "phase": "approved",
                    "auto": True,
                    "tool_id": details.get("tool_id"),
                    "tool_name": details.get("tool_name"),
                    "approval_id": outcome.approval_id,
                },
            )
            return
        state.transcript.append(f"等待确认：{details.get('summary')}")
        outcome.surfaced = True
        yield self._event(plan, state, CHAT_EVENT_APPROVAL_REQUIRED, details)
        decision = await self._await_decision(plan, outcome.approval_id)
        outcome.decision = decision
        if decision != "APPROVED":
            state.transcript.append(f"用户未批准 {details.get('tool_name')}（{decision}）。")
            yield self._event(
                plan,
                state,
                CHAT_EVENT_TOOL_CALL,
                {
                    "phase": "rejected",
                    "tool_id": details.get("tool_id"),
                    "tool_name": details.get("tool_name"),
                    "decision": decision,
                },
            )
            await self._safe_stop(run.instance_id, "APPROVAL_REJECTED")
            return
        if outcome.kind == _KIND_CHANGESET and outcome.changeset_id:
            await self._changesets.approve(
                outcome.changeset_id,
                outcome.approval_id,
                actor_id=plan.session.client_id or "user",
            )
        yield self._event(
            plan,
            state,
            CHAT_EVENT_TOOL_CALL,
            {
                "phase": "approved",
                "auto": False,
                "tool_id": details.get("tool_id"),
                "tool_name": details.get("tool_name"),
                "approval_id": outcome.approval_id,
            },
        )

    async def _prepare_approval(
        self,
        plan: ChatTurnPlan,
        run: ChatAgentRunPlan,
        checkpoint: Mapping[str, Any],
        outcome: _ApprovalOutcome,
    ) -> tuple[dict[str, Any], _ApprovalOutcome]:
        tool_id = str(checkpoint.get("tool_id") or "")
        tool_input = dict(checkpoint.get("input") or {})
        resource_scope = tuple(checkpoint.get("resource_scope") or ())
        snapshot = await self._instances.get_snapshot(run.instance_id)
        tool = await self._tools.resolve(snapshot, tool_id)
        assessment = self._tools.assess(tool)
        granted = tool.tool_id in self._session_grants.get(run.session_id, set()) or (
            getattr(snapshot, "permission_ceiling", None) == "R4"
        )
        mode_auto = _mode_auto_approves(self._approval_mode, tool, assessment)

        if tool.name in _WRITE_TOOLS or assessment.changeset_required:
            details, change = await self._prepare_changeset_approval(
                plan, run, tool.name, tool.tool_id, tool_input, assessment
            )
            outcome.kind = _KIND_CHANGESET
            outcome.approval_id = str(details.pop("approval_id"))
            self._approval_tool_ids[outcome.approval_id] = tool.tool_id
            outcome.changeset_id = str(details.pop("changeset_id"))
            # 客户端要靠 approval_id 渲染审批弹窗并回传决策，弹出后必须回填。
            details["approval_id"] = outcome.approval_id
            outcome.auto = granted or (
                mode_auto
                and not change["sensitive"]
                and len(change["content"]) <= _MAX_AUTO_WRITE_BYTES
            )
            if outcome.auto:
                await self._approval_service.approve(
                    outcome.approval_id,
                    actor_id=plan.session.client_id or "user",
                    reason="SESSION_GRANT" if granted else "AUTO_APPROVAL_MODE",
                )
                await self._changesets.approve(
                    outcome.changeset_id,
                    outcome.approval_id,
                    actor_id=plan.session.client_id or "user",
                )
            if tool.name in _WRITE_TOOLS:
                self._write_snapshots[run.instance_id] = _WriteSnapshot(
                    relative_path=change["relative_path"],
                    previous=change["previous"],
                    tool_id=tool.tool_id,
                )
            return details, outcome

        scope = ToolApprovalScope(
            project_id=run.project_id,
            tool_id=tool.tool_id,
            tool_version=tool.version,
            input_payload=tool_input,
            resource_scope=resource_scope,
        )
        approval = await self._approvals.request(
            scope,
            requested_by=plan.session.client_id or "user",
            task_id=run.task_id,
            attempt_id=run.attempt_id,
            ttl_seconds=self._approval_timeout + _APPROVAL_TTL_SLACK_SECONDS,
        )
        outcome.kind = _KIND_TOOL
        outcome.approval_id = approval.approval_id
        self._approval_tool_ids[outcome.approval_id] = tool.tool_id
        outcome.auto = granted or mode_auto
        if outcome.auto:
            await self._approval_service.approve(
                approval.approval_id,
                actor_id=plan.session.client_id or "user",
                reason="SESSION_GRANT" if granted else "AUTO_APPROVAL_MODE",
            )
        details = _approval_payload(
            approval_id=approval.approval_id,
            kind=_KIND_TOOL,
            tool_name=tool.name,
            tool_id=tool.tool_id,
            assessment=assessment,
            target_path=_display_target(tool.name, tool_input),
            input_payload=tool_input,
            diff_preview="",
            sensitive=self._is_sensitive(tool_input),
            expires_at=approval.expires_at,
        )
        return details, outcome

    async def _prepare_changeset_approval(
        self,
        plan: ChatTurnPlan,
        run: ChatAgentRunPlan,
        tool_name: str,
        tool_id: str,
        tool_input: dict[str, Any],
        assessment: RiskAssessment,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        root = await self._project_root(run.project_id)
        try:
            change = _simulate_write(tool_name, tool_input, root, self._sensitive)
        except SandboxViolation as exc:
            raise ValidationFailed(str(exc) or "路径不合法", details={"tool": tool_name}) from exc
        except OSError as exc:
            # 目标被占用/无权限时不能把底层异常抛到流式生成器外，否则 SSE 直接断开。
            raise ValidationFailed(
                f"无法访问目标文件：{type(exc).__name__}",
                details={"tool": tool_name, "path": tool_input.get("path")},
            ) from exc
        if change["operation"] == "DELETE":
            if change["is_dir"]:
                raise ValidationFailed(
                    "目标是目录，file.delete 只能删除单个文件",
                    details={"path": change["relative_path"]},
                )
            if not change["exists"]:
                raise ValidationFailed(
                    "目标文件不存在，无法删除", details={"path": change["relative_path"]}
                )
        elif change["is_dir"]:
            raise ValidationFailed(
                "目标路径是目录，不能作为文件写入",
                details={"path": change["relative_path"]},
            )
        elif tool_name == "file.create" and change["exists"]:
            raise ValidationFailed(
                "目标文件已存在，file.create 不会覆盖；如需修改请改用 file.write 或 file.patch",
                details={"path": change["relative_path"]},
            )
        items = [
            {
                "resource_path": change["relative_path"],
                "operation_type": change["operation"],
                "old_content_hash": (
                    change["old_sha256"]
                    if change["operation"] == "DELETE"
                    else _sha256(change["previous"])
                    if change["previous"] is not None
                    else None
                ),
                "new_content_hash": _sha256(change["content"]),
            }
        ]
        changeset = await self._changesets.create(
            project_id=run.project_id,
            title=f"Agent 变更 {change['relative_path']}"[:256],
            items=items,
            description=f"来自聊天会话 {plan.session.session_id} 的 Agent 变更建议",
            task_id=run.task_id,
            attempt_id=run.attempt_id,
            created_by=plan.session.client_id,
        )
        validation = await self._changesets.validate(changeset.changeset_id)
        if validation.get("status") != "VALID":
            raise ValidationFailed(
                "变更集校验未通过，已取消本次操作",
                details={"errors": validation.get("errors", [])},
            )
        approval = await self._changesets.submit_for_approval(
            changeset.changeset_id,
            requested_by=plan.session.client_id,
            ttl_seconds=self._approval_timeout + _APPROVAL_TTL_SLACK_SECONDS,
        )
        details = _approval_payload(
            approval_id=approval.approval_id,
            kind=_KIND_CHANGESET,
            tool_name=tool_name,
            tool_id=tool_id,
            assessment=assessment,
            target_path=change["relative_path"],
            input_payload=tool_input,
            diff_preview=change["diff"],
            sensitive=change["sensitive"],
            expires_at=approval.expires_at,
        )
        details["changeset_id"] = changeset.changeset_id
        return details, change

    async def _await_decision(self, plan: ChatTurnPlan, approval_id: str) -> str:
        deadline = asyncio.get_running_loop().time() + self._approval_timeout
        while True:
            if plan.cancel_event is not None and plan.cancel_event.is_set():
                await self._safe_cancel_approval(approval_id)
                return "CANCELLED"
            approval = await self._approval_service.get(approval_id)
            status = approval.status
            if status == APPROVAL_APPROVED:
                return "APPROVED"
            if status == APPROVAL_EXPIRED:
                # 服务端先过期与本地等待超时等价，按超时收尾以免误报“用户拒绝”。
                await self._safe_cancel_approval(approval_id)
                return "TIMEOUT"
            if status in {APPROVAL_REJECTED, APPROVAL_CANCELLED}:
                return "REJECTED"
            if asyncio.get_running_loop().time() >= deadline:
                await self._safe_cancel_approval(approval_id)
                return "TIMEOUT"
            await asyncio.sleep(self._poll_interval)

    async def _safe_cancel_approval(self, approval_id: str) -> None:
        try:
            await self._approval_service.cancel(
                approval_id, actor_id="system:timeout", reason="APPROVAL_TIMEOUT"
            )
        except AppError:
            pass

    # ---- 内部：恢复辅助 ----

    async def _latest_run_link(self, session_id: str) -> ChatAgentRunModel | None:
        async with self._database.session() as session:
            return await ChatAgentRunRepository(session).latest_for_session(session_id)

    async def _continuation_prefix(self, link: ChatAgentRunModel) -> str | None:
        """上一轮以 WAITING_INPUT 结束时，把原任务与追问带入下一轮上下文。"""

        try:
            instance = await self._instances.get(link.instance_id)
        except AppError:
            return None
        if instance.status != INSTANCE_WAITING_INPUT:
            return None
        parts: list[str] = []
        try:
            task = await self._tasks.get(link.task_id)
        except AppError:
            task = None
        if task is not None and task.description:
            parts.append(f"上一轮任务：{task.description.strip()}")
        try:
            checkpoint = await self._checkpoints.latest(link.instance_id)
        except AppError:
            checkpoint = None
        pending = checkpoint.state.get("pending_action") if checkpoint is not None else None
        question = (
            str(pending.get("question") or "").strip() if isinstance(pending, Mapping) else ""
        )
        if question:
            parts.append(f"你上一轮向用户追问：{question}")
        if not parts:
            return None
        parts.append("用户已在最新消息中补充信息，请结合上一轮任务继续完成，不要从头重来。")
        return "\n".join(parts)

    async def _link_instance(
        self,
        *,
        session_id: str,
        instance_id: str,
        task_id: str,
        attempt_id: str,
        max_tokens: int | None,
        max_cost: float | None,
    ) -> None:
        async with self._database.session() as session, transaction(session):
            await ChatAgentRunRepository(session).add(
                ChatAgentRunModel(
                    run_id="chr_" + uuid4().hex[:12],
                    session_id=session_id,
                    instance_id=instance_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    max_tokens=max_tokens,
                    max_cost=max_cost,
                    created_at=self._clock(),
                )
            )

    def _budget_override(self, run: ChatAgentRunPlan) -> dict[str, Any]:
        override: dict[str, Any] = {}
        if run.max_cost is not None:
            override["max_cost"] = run.max_cost
        return override

    @staticmethod
    def _override_from_link(link: ChatAgentRunModel) -> dict[str, Any]:
        override: dict[str, Any] = {}
        if link.max_cost is not None:
            override["max_cost"] = float(link.max_cost)
        return override

    async def _latest_checkpoint(self, instance_id: str) -> dict[str, Any]:
        try:
            latest = await self._checkpoints.latest(instance_id)
        except AppError:
            return {}
        if latest is None:
            return {}
        return dict(latest.state.get("pending_action") or {})

    async def _latest_approval(
        self, task_id: str, project_id: str, *, status: str = APPROVAL_APPROVED
    ) -> ApprovalView | None:
        page = await self._approval_service.list(project_id=project_id, limit=200)
        candidates = [
            item
            for item in page["items"]
            if item.task_id == task_id
            and item.status == status
            and item.target_type in {TARGET_CHANGESET_HASH, TARGET_TOOL_REQUEST}
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.requested_at)

    async def _pending_approval_payload(
        self, instance: InstanceView, checkpoint: Mapping[str, Any], approval: ApprovalView
    ) -> dict[str, Any] | None:
        """重建待审批动作的审批面板数据（断线重连后前端已丢失原事件）。"""

        tool_id = str(checkpoint.get("tool_id") or "")
        if not tool_id:
            return None
        tool_input = dict(checkpoint.get("input") or {})
        try:
            snapshot = await self._instances.get_snapshot(instance.instance_id)
            tool = await self._tools.resolve(snapshot, tool_id)
        except AppError:
            return None
        self._approval_tool_ids[approval.approval_id] = tool.tool_id
        assessment = self._tools.assess(tool)
        target_path = _display_target(tool.name, tool_input)
        diff_preview = ""
        sensitive = self._is_sensitive(tool_input)
        if approval.target_type == TARGET_CHANGESET_HASH:
            try:
                root = await self._project_root(instance.project_id)
                change = _simulate_write(tool.name, tool_input, root, self._sensitive)
            except AppError, OSError:
                # 断线期间目标文件可能已被删除或占用，重建预览失败不能影响恢复接口。
                change = None
            if change is not None:
                target_path = change["relative_path"]
                diff_preview = change["diff"]
                sensitive = bool(change["sensitive"])
        details = _approval_payload(
            approval_id=approval.approval_id,
            kind=_KIND_CHANGESET if approval.target_type == TARGET_CHANGESET_HASH else _KIND_TOOL,
            tool_name=tool.name,
            tool_id=tool.tool_id,
            assessment=assessment,
            target_path=target_path,
            input_payload=tool_input,
            diff_preview=diff_preview,
            sensitive=sensitive,
            expires_at=approval.expires_at,
        )
        if approval.target_type == TARGET_CHANGESET_HASH:
            details["changeset_id"] = approval.target_id
        return details

    async def _prepare_write_snapshot(
        self, instance: InstanceView, checkpoint: Mapping[str, Any]
    ) -> _WriteSnapshot | None:
        tool_id = str(checkpoint.get("tool_id") or "")
        try:
            snapshot = await self._instances.get_snapshot(instance.instance_id)
            tool = await self._tools.resolve(snapshot, tool_id)
        except AppError:
            return None
        if tool.name not in _WRITE_TOOLS:
            return None
        root = await self._project_root(instance.project_id)
        sandbox = PathSandbox(root, sensitive=self._sensitive)
        raw = str(dict(checkpoint.get("input") or {}).get("path") or "")
        relative = raw.removeprefix("res://")
        try:
            target = sandbox.resolve(relative)
        except AppError:
            return None
        previous: str | None = None
        if target.is_file():
            try:
                previous = target.read_text(encoding="utf-8", errors="replace")
            except OSError:
                # 读不到原内容就无法保证失败回退，放弃快照即可，不能中断恢复流程。
                return None
        return _WriteSnapshot(relative_path=relative, previous=previous, tool_id=tool.tool_id)

    # ---- 内部：收尾与工具 ----

    async def _terminal(
        self,
        plan: ChatTurnPlan,
        run: ChatAgentRunPlan,
        state: _StreamState,
        event_type: str,
        error_code: str | None,
    ) -> AsyncIterator[Any]:
        usage = self._usage_payload(run)
        if usage and usage.get("total_tokens"):
            yield self._event(plan, state, CHAT_EVENT_USAGE, usage)
        content = self._render_content(state)
        if event_type == CHAT_EVENT_COMPLETED:
            payload = {"content": content, "usage": usage}
            if state.final_reason:
                payload["summary"] = state.final_reason
            yield self._event(plan, state, CHAT_EVENT_COMPLETED, payload)
        else:
            # 失败/取消只展示最后一条原因；工具轨迹已通过 chat.tool_call 事件
            # 逐条展示在前端，这里不再把整段轨迹塞进错误提示。
            if state.transcript:
                content = state.transcript[-1]
            yield self._event(
                plan,
                state,
                event_type,
                {"error_code": error_code, "message": content},
            )

    def _render_content(self, state: _StreamState) -> str:
        # 回答只保留模型的最终结论；过程轨迹（授权、写入校验、进度提示）
        # 通过 chat.tool_call 展示在执行过程区，不并入正文。
        final_reason = (state.final_reason or "").strip()
        if final_reason and final_reason != "AGENT_COMPLETED":
            return final_reason
        if state.answer:
            return state.answer
        lines = [line for line in state.transcript if line.strip()]
        return "\n".join(lines)

    def _event(self, plan: ChatTurnPlan, state: _StreamState, event_type: str, payload: dict):
        event = make_event(
            session_id=plan.session.session_id,
            message_id=plan.assistant_message_id,
            sequence=state.sequence,
            event_type=event_type,
            payload=payload,
            timestamp=self._clock(),
        )
        state.sequence += 1
        return event

    async def _cancel_run(self, run: ChatAgentRunPlan) -> None:
        await self._safe_stop(run.instance_id, "USER_CANCELLED")

    async def _safe_stop(self, instance_id: str, reason: str) -> None:
        try:
            instance = await self._instances.get(instance_id)
            if instance.status in {INSTANCE_PAUSED, INSTANCE_WAITING_INPUT}:
                await self._lifecycle.resume(instance_id)
            await self._lifecycle.stop(instance_id, reason=reason)
        except AppError:
            pass

    async def _collect_usage(self, run: ChatAgentRunPlan) -> None:
        await self._collect_usage_for(run.instance_id)

    async def _collect_usage_for(self, instance_id: str) -> None:
        # 一个聊天回合可能因审批/断点续跑拆成多次执行，必须汇总全部执行，
        # 只取最后一次会低估用量，导致 max_tokens / max_cost 上限失效。
        executions = await self._executions.list_for_instance(instance_id)
        totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "cost": 0.0}
        for execution in executions:
            usage = execution.budget_usage
            totals["input_tokens"] += int(usage.get("input_tokens", 0) or 0)
            totals["output_tokens"] += int(usage.get("output_tokens", 0) or 0)
            totals["cost"] += float(usage.get("cost", 0.0) or 0.0)
        totals["total_tokens"] = totals["input_tokens"] + totals["output_tokens"]
        self._usage[instance_id] = totals

    async def _budget_exceeded(self, run: ChatAgentRunPlan) -> bool:
        totals = self._usage.get(run.instance_id, {})
        if run.max_tokens is not None and int(totals.get("total_tokens", 0)) > run.max_tokens:
            return True
        return run.max_cost is not None and float(totals.get("cost", 0.0)) > run.max_cost

    def _usage_payload(self, run: ChatAgentRunPlan) -> dict[str, Any]:
        totals = self._usage.get(run.instance_id, {})
        if not totals:
            return {}
        return {
            "input_tokens": totals.get("input_tokens", 0),
            "output_tokens": totals.get("output_tokens", 0),
            "total_tokens": totals.get("total_tokens", 0),
            "max_tokens": run.max_tokens,
            "estimated_cost": round(float(totals.get("cost", 0.0) or 0.0), 6),
            "max_cost": run.max_cost,
        }

    async def _project_root(self, project_id: str) -> Path:
        project = await self._projects.get(project_id)
        return Path(project.project_root)

    def _is_sensitive(self, tool_input: Mapping[str, Any]) -> bool:
        raw = str(tool_input.get("path") or "")
        relative = raw.removeprefix("res://")
        return bool(relative) and self._sensitive.is_sensitive(relative)

    def _restore(self, sandbox: PathSandbox, snapshot: _WriteSnapshot) -> None:
        try:
            target = sandbox.resolve(snapshot.relative_path)
        except AppError:
            return
        try:
            if snapshot.previous is None:
                if target.exists():
                    target.unlink()
            else:
                target.write_text(snapshot.previous, encoding="utf-8")
        except OSError:
            pass


async def _swallow(task: asyncio.Task[Any], *, timeout: float | None = None) -> bool:
    """有界等待任务结束并吞掉内层任务自身的取消/异常，返回是否已在预算内结束。

    只收敛内层任务的结果：当前协程自身被取消时，``asyncio.wait`` 会直接抛出
    ``CancelledError``，不得在此吞掉，必须继续向调用方传播。
    """

    limit = STREAM_TASK_SETTLE_TIMEOUT if timeout is None else timeout
    done, _ = await asyncio.wait({task}, timeout=limit)
    if task not in done:
        logger.warning(
            "agent task did not settle within %.2fs: %s",
            limit,
            task.get_name(),
        )
        return False
    if task.cancelled():
        logger.debug("agent task cancelled: %s", task.get_name())
        return True
    error = task.exception()
    if error is None:
        return True
    if isinstance(error, asyncio.CancelledError):
        # 内层任务以 CancelledError 结束；当前协程自身也在取消中时必须继续传播。
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise error
        return True
    logger.debug("agent task finished with error: %s", error)
    return True


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except TypeError, ValueError:
        return None
    return number if number > 0 else None


def _positive_float(value: Any) -> float | None:
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if number > 0 else None


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _display_target(tool_name: str, tool_input: Mapping[str, Any]) -> str:
    if "path" in tool_input:
        return str(tool_input.get("path") or "")
    if "command" in tool_input:
        return str(tool_input.get("command") or "")
    return ""


def _approval_payload(
    *,
    approval_id: str,
    kind: str,
    tool_name: str,
    tool_id: str,
    assessment: RiskAssessment,
    target_path: str,
    input_payload: Mapping[str, Any],
    diff_preview: str,
    sensitive: bool,
    expires_at: datetime | None,
) -> dict[str, Any]:
    summary = f"{tool_name}"
    if target_path:
        summary = f"{tool_name} → {target_path}"
    return {
        "approval_id": approval_id,
        "kind": kind,
        "tool_id": tool_id,
        "tool_name": tool_name,
        "risk_level": assessment.level,
        "target_path": target_path,
        "summary": summary,
        "input": _redact(dict(input_payload)),
        "diff_preview": diff_preview,
        "sensitive": sensitive,
        "default_decision": DECISION_REJECT if sensitive else DECISION_APPROVE_ONCE,
        "options": [DECISION_APPROVE_ONCE, DECISION_APPROVE_SESSION, DECISION_REJECT],
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


_SECRET_KEYS = frozenset({"api_key", "token", "password", "secret", "authorization"})


def _redact(payload: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, value in payload.items():
        if key.lower() in _SECRET_KEYS:
            redacted[key] = "***"
        elif isinstance(value, str) and len(value) > 400:
            redacted[key] = value[:400] + "…"
        else:
            redacted[key] = value
    return redacted


def _simulate_write(
    tool_name: str,
    tool_input: Mapping[str, Any],
    root: Path,
    sensitive: SensitivePolicy,
) -> dict[str, Any]:
    raw_path = str(tool_input.get("path") or "")
    relative = raw_path.removeprefix("res://")
    sandbox = PathSandbox(root, sensitive=sensitive)
    target = sandbox.resolve(relative, check_sensitive=False)
    exists = target.is_file()
    is_dir = target.is_dir()
    previous: str | None = None
    old_sha256: str | None = None
    if exists:
        if tool_name == "file.delete":
            # 删除可能是大体积二进制资源，只读取预览所需的一小段，
            # 旧内容哈希仍按完整字节流计算，避免整文件读入内存。
            with target.open("rb") as handle:
                previous = (
                    handle.read(_DELETE_PREVIEW_MAX_BYTES)
                    .decode("utf-8", errors="replace")
                    .replace("\r\n", "\n")
                    .replace("\r", "\n")
                )
            old_sha256 = _file_sha256(target)
        else:
            previous = target.read_text(encoding="utf-8", errors="replace")
    if tool_name == "file.delete":
        content = ""
        operation = "DELETE"
    elif tool_name == "file.patch":
        old_text = str(tool_input.get("old_text") or "")
        new_text = str(tool_input.get("new_text") or "")
        if previous is None:
            raise ValidationFailed(
                "补丁目标文件不存在，无法修改，请先确认路径",
                details={"path": raw_path},
            )
        if old_text and old_text not in previous:
            raise ValidationFailed(
                "补丁未匹配：old_text 在文件中不存在，请先用 file.read 读取当前内容再修改",
                details={"path": raw_path},
            )
        content = previous.replace(old_text, new_text) if old_text else previous
        operation = "UPDATE"
    else:
        content = str(tool_input.get("content") or "")
        operation = "CREATE" if previous is None else "UPDATE"
    diff = _diff_preview(
        relative,
        previous,
        content,
        sensitive=bool(sensitive.reason(relative)),
        operation=operation,
        truncated=bool(
            exists
            and tool_name == "file.delete"
            and target.stat().st_size > _DELETE_PREVIEW_MAX_BYTES
        ),
    )
    return {
        "relative_path": relative,
        "previous": previous,
        "content": content,
        "operation": operation,
        "diff": diff,
        "sensitive": bool(sensitive.reason(relative)),
        "exists": exists,
        "is_dir": is_dir,
        "old_sha256": old_sha256,
    }


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _diff_preview(
    relative: str,
    previous: str | None,
    content: str,
    *,
    sensitive: bool,
    operation: str = "UPDATE",
    truncated: bool = False,
) -> str:
    if sensitive:
        return (
            "敏感文件：不展示内容预览，批准后才会删除。"
            if operation == "DELETE"
            else "敏感文件：不展示内容预览，批准后才会写入。"
        )
    if operation == "DELETE":
        header = f"将删除文件：res://{relative}"
        if truncated:
            header += f"（文件较大，仅展示前 {_DELETE_PREVIEW_MAX_BYTES // 1024} KB）"
        if previous is None:
            return header + "（文件不存在）。"
        if "\x00" in previous:
            return header + "（二进制内容，不展示预览）。"
        removed = "\n".join(
            difflib.unified_diff(
                previous.splitlines(),
                [],
                fromfile=f"res://{relative}（当前）",
                tofile="/dev/null",
                lineterm="",
            )
        )
        body = removed or "（当前内容为空）"
        return (header + "\n" + body)[:4000]
    before = [] if previous is None else previous.splitlines()
    after = content.splitlines()
    lines = list(
        difflib.unified_diff(
            before,
            after,
            fromfile=f"res://{relative}（当前）",
            tofile=f"res://{relative}（修改后）",
            lineterm="",
        )
    )
    if not lines:
        return "内容无变化。"
    return "\n".join(lines)[:4000]

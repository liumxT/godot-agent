"""Agent Execution Loop（E6-T07）。

执行顺序：校验绑定 → 初始化 → 认领 RUNNING → 创建 Execution → 装配 Context →
调用 Model Gateway → 解析 Action → 执行 Action → 记录事件 → 决定下一步。

边界：

- 只通过 Model Gateway 与 Tool System 工作，不直接操作项目文件或厂商 SDK；
- 模型返回 UNKNOWN 时进入 UNKNOWN，不自动重试；
- 需要审批（R3+）或用户输入时停在 WAITING_*，不继续执行；
- 预算由定义快照限制：调用前预留、完成后结算，超限按 Budget Profile 处理；
- 每轮结束写 Checkpoint，暂停/审批等待/终止时也写 Checkpoint，便于恢复。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from core.errors import (
    AgentBudgetExceeded,
    AgentStateInvalid,
    AppError,
    ModelCallFailed,
    ModelRequestUnknown,
)
from core.logging import get_logger
from core.security.tokens import utcnow
from modules.agent_runtime.budget import BudgetManager, BudgetTracker
from modules.agent_runtime.checkpoint import CheckpointService
from modules.agent_runtime.context_binding import AgentContextBindingService
from modules.agent_runtime.events import AgentEventService
from modules.agent_runtime.execution import AgentExecutionService, ExecutionView
from modules.agent_runtime.instance import AgentInstanceService, ConfigSnapshotView, InstanceView
from modules.agent_runtime.lifecycle import AgentLifecycleService
from modules.agent_runtime.model_binding import AgentModelBindingService, BoundModel
from modules.agent_runtime.models import (
    ACTION_ANALYZE,
    ACTION_COMPLETE_EXECUTION,
    ACTION_CREATE_PLAN,
    ACTION_EXECUTE_TOOL,
    ACTION_FAIL_EXECUTION,
    ACTION_REPORT_PROGRESS,
    ACTION_REQUEST_APPROVAL,
    ACTION_REQUEST_USER_INPUT,
    ACTION_UPDATE_PLAN,
    BUDGET_EXCEED_PAUSE,
    BUDGET_EXCEED_STOP,
    BUDGET_EXCEED_WAITING_INPUT,
    EVENT_ACTION_PARSE_FAILED,
    EVENT_APPROVAL_REQUESTED,
    EVENT_BUDGET_EXCEEDED,
    EVENT_MODEL_REQUEST_COMPLETED,
    EVENT_MODEL_REQUEST_STARTED,
    EVENT_PROGRESS,
    EVENT_TOOL_REQUEST_COMPLETED,
    EVENT_TOOL_REQUEST_STARTED,
    EXECUTION_PAUSED,
    EXECUTION_STOPPED,
    INSTANCE_CREATED,
    INSTANCE_PAUSED,
    INSTANCE_PAUSING,
    INSTANCE_READY,
    INSTANCE_RUNNING,
    INSTANCE_STOPPING,
    INSTANCE_TERMINAL_STATUSES,
    INSTANCE_WAITING_APPROVAL,
    INSTANCE_WAITING_INPUT,
    STEP_READY,
    STEP_TERMINAL_STATUSES,
)
from modules.agent_runtime.planning import PlanningService, StepView
from modules.agent_runtime.response_parser import AgentAction, AgentResponseParser
from modules.agent_runtime.tool_binding import AgentToolBindingService
from modules.model_gateway.cost import calculate_cost
from modules.model_gateway.models import REQUEST_SUCCEEDED, REQUEST_UNKNOWN
from modules.model_gateway.schemas import (
    MESSAGE_ASSISTANT,
    MESSAGE_USER,
    ModelMessage,
    ModelResponse,
    ModelUsage,
    TextPart,
)
from modules.tool.execution import (
    EXECUTION_FAILED,
    EXECUTION_SUCCEEDED,
    EXECUTION_TIMEOUT,
    EXECUTION_UNKNOWN,
)
from modules.tool.registry import ToolView

__all__ = ["AgentExecutionLoop", "LoopResult"]

_LOOP_COMPLETED = "COMPLETED"
_LOOP_FAILED = "FAILED"
_LOOP_PAUSED = "PAUSED"
_LOOP_STOPPED = "STOPPED"
_LOOP_WAITING_APPROVAL = "WAITING_APPROVAL"
_LOOP_WAITING_INPUT = "WAITING_INPUT"
_LOOP_UNKNOWN = "UNKNOWN"

_DEFAULT_LIMITS = {
    "max_iterations": 30,
    "max_model_calls": 40,
    "max_tool_calls": 60,
}
_INTERRUPTED_STATUSES = frozenset({INSTANCE_PAUSING, INSTANCE_PAUSED, INSTANCE_STOPPING})

# 解析失败后的恢复策略：回灌纠错提示并重试两次；超过后才终止。
_MAX_PARSE_RECOVERIES = 2
# 计划未完成却宣布完成时的纠正次数：回灌剩余步骤让模型继续，超过后才判定失败。
_MAX_COMPLETE_RECOVERIES = 2
_PARSE_PREVIEW_CHARS = 1200

# 计划创建/更新失败后的纠正次数：回灌错误让模型改对参数，超过后才判定失败。
_MAX_PLAN_FAILURES = 2

# 工具失败后的恢复策略：可恢复错误回灌给模型自行纠正；连续失败达到 3 次即终止。
# 路径不存在（FILE_NOT_FOUND）多为模型猜测目录所致，放宽恢复次数并附根目录清单。
_MAX_TOOL_FAILURES = 3
_MAX_NOT_FOUND_FAILURES = 4
_RECOVERABLE_TOOL_ERRORS = frozenset(
    {
        "INVALID_REQUEST",
        "TOOL_INPUT_INVALID",
        "FILE_PATH_DENIED",
        "FILE_NOT_FOUND",
        "FILE_ALREADY_EXISTS",
        "FILE_BINARY_NOT_SUPPORTED",
        "FILE_TOO_LARGE",
        "FILE_PATCH_MISMATCH",
        "FILE_OPERATION_FAILED",
        "TOOL_UNSUPPORTED",
        "EDITOR_NOT_CONNECTED",
        "EDITOR_COMMAND_TIMEOUT",
        "EDITOR_COMMAND_FAILED",
        "AGENT_PERMISSION_DENIED",
        "PERMISSION_DENIED",
        "COMMAND_BLOCKED",
        "COMMAND_PATH_DENIED",
        "COMMAND_EXIT_NONZERO",
        "COMMAND_EXECUTION_FAILED",
        "COMMAND_TIMEOUT",
        "FILE_INVALID_CONTENT",
        "TOOL_ARGUMENT_INVALID",
        "TOOL_EXECUTION_FAILED",
        "SCENE_UNAVAILABLE",
        "NODE_NOT_FOUND",
    }
)

_WRITE_PERMISSIONS = frozenset({"project.write", "project.admin"})


def _derive_resource_scope(tool: ToolView, tool_input: Mapping[str, Any]) -> tuple[str, ...]:
    """从工具输入推导资源范围。

    写权限工具必须带资源范围才能通过权限引擎校验：
    有 ``path`` 时锁定对应文件；命令类工具没有路径参数，按项目根授权。
    """

    raw_path = str(tool_input.get("path") or "").strip()
    if raw_path:
        ref = raw_path if raw_path.startswith(("res://", "user://")) else f"res://{raw_path}"
        return (f"file:{ref}",)
    if _WRITE_PERMISSIONS & set(tool.required_permissions):
        return ("file:res://",)
    return ()


_logger = get_logger("backend.agent")


@dataclass(frozen=True, slots=True)
class LoopResult:
    instance_id: str
    execution_id: str
    status: str
    iterations: int
    reason: str | None = None
    detail: str | None = None


@dataclass(slots=True)
class _RunState:
    """单次 run 内的连续失败计数，成功一次即清零。"""

    tool_failures: int = 0
    # 模型在计划未完成时抢先宣布完成的纠正次数（防止安全网直接判失败）。
    complete_recoveries: int = 0
    # 计划创建/更新参数不合法时的纠正次数（防止一处计划错误直接终止整轮）。
    plan_failures: int = 0


def _usage_cost(usage: ModelUsage, bound: BoundModel) -> float:
    """按当前生效价格估算本次调用费用（无价格时返回 0，不猜测金额）。"""

    if bound.price is None:
        return 0.0
    breakdown = calculate_cost(usage, bound.price)
    total = Decimal(0)
    for part in (
        breakdown.input_cost,
        breakdown.output_cost,
        breakdown.cached_input_cost,
        breakdown.additional_cost,
    ):
        if part is not None:
            total += part
    return float(total)


_MAX_TOOL_FEEDBACK_CHARS = 16000
_MAX_HISTORY_CHARS = 100000
_MAX_RESTORED_TOOL_RESULTS = 20


def _tool_feedback(tool_name: str, output: Mapping[str, Any] | None) -> str:
    """把工具结果转成模型可读的用户消息，过长时截断以控制上下文体积。"""

    text = json.dumps(output, ensure_ascii=False, default=str) if output is not None else "null"
    if len(text) > _MAX_TOOL_FEEDBACK_CHARS:
        suffix = f"\n...(结果过长已截断，共 {len(text)} 字符)"
        if tool_name == "file.read":
            suffix += "；请用 offset/limit 分段读取（每段不超过 8000 字符），不要放弃"
        text = text[:_MAX_TOOL_FEEDBACK_CHARS] + suffix
    return f"工具 {tool_name} 执行成功，结果如下（json）：\n{text}"


def _preview(content: str | None) -> str:
    """截断模型原始回复，避免事件与日志写入过多内容。"""

    text = content or ""
    if len(text) <= _PARSE_PREVIEW_CHARS:
        return text
    return text[:_PARSE_PREVIEW_CHARS] + f"...(共 {len(text)} 字符)"


def _tool_failure_feedback(
    tool_name: str,
    code: str,
    message: str,
    root_listing: str = "",
    details: Mapping[str, Any] | None = None,
) -> str:
    """把可恢复的工具失败翻译成模型可理解、可据以纠正的用户消息。"""

    hint = "请根据错误信息调整参数或改用其他工具，不要重复同样的失败调用。"
    if code == "TOOL_INPUT_INVALID":
        hint = (
            "工具参数不符合 Schema，本次调用没有执行。请按工具要求补齐必需参数后再调用，"
            "不要重复提交同样的空参数或错误参数。"
        )
        errors = details.get("errors") if details else None
        if isinstance(errors, list) and errors:
            listed = "\n".join(f"- {item}" for item in errors[:10])
            hint += f"\n具体校验错误：\n{listed}"
    elif code == "FILE_PATH_DENIED" and "敏感" in message:
        hint = (
            "该文件属于敏感文件，禁止用 file.read 读取。项目配置请改用 "
            "godot.project.get_settings 或 godot.project.get_info；"
            "其他需求请改用非敏感文件。"
        )
    elif code == "PERMISSION_DENIED":
        reasons = details.get("reasons") if details else None
        listed = (
            "\n".join(f"- {item}" for item in reasons[:10])
            if isinstance(reasons, list) and reasons
            else ""
        )
        hint = (
            "本次工具调用没有通过权限检查，请求未被执行。不要原样重复同一调用。"
            "请检查资源范围与参数：写文件必须给出项目内 res:// 路径且属于已授权目录；"
            "不确定时应改用 file.read / file.list 等只读工具继续任务。"
        )
        if listed:
            hint += f"\n权限检查拒绝原因：\n{listed}"
    elif code in {"SCENE_UNAVAILABLE", "NODE_NOT_FOUND"}:
        hint = (
            "场景或节点不可用（可能未打开、路径写错或不存在）。请先用 godot.scene.list / "
            "godot.scene.get / godot.node.list 确认真实路径后重试，不要猜测路径。"
        )
    elif code == "TOOL_ARGUMENT_INVALID":
        hint = (
            "编辑器工具拒绝了本次参数。请对照工具要求修正参数后重试；场景路径必须 res:// 开头，"
            "节点路径必须是相对场景根节点的真实路径。"
        )
    elif code == "INVALID_REQUEST":
        hint = (
            "工具参数没有通过执行前校验（例如路径为空或变更集内容不合法）。"
            "请先确认文件路径等参数再重试；修改文件前建议先用 file.read 读取当前内容，"
            "保证 file.patch 的 old_text 与文件中的文本完全一致。"
        )
    elif code == "FILE_NOT_FOUND":
        hint = (
            "文件或目录不存在。请立即调用 file.list（path 为 res://，recursive 为 false）"
            "确认项目根目录结构，再从真实存在的路径中选择，不要猜测目录名。"
        )
        if root_listing:
            hint += f"\n项目根目录 res:// 的实际内容如下（json）：\n{root_listing}"
    elif code in {"COMMAND_BLOCKED", "COMMAND_PATH_DENIED"}:
        hint = (
            "该命令不在只读白名单内，已被拒绝。可用命令："
            "godot --headless --check-only（可带 --path . 与 --script res://...），"
            "以及 git status/diff/log/show/branch/rev-parse/ls-files（仅当项目是 git 仓库时）。"
            "请改用这些命令，或改用 file.* 工具，不要重复同样的命令。"
        )
    elif code == "COMMAND_EXIT_NONZERO":
        if "not a git repository" in message:
            hint = (
                "当前项目不是 git 仓库，git 命令无法使用。请改用 file.list / file.read "
                "了解项目现状，不要再执行任何 git 命令。"
            )
        else:
            hint = (
                "命令已执行但退出码非零，错误输出见上。请读取输出中的具体错误并修复对应文件，"
                "修复后再执行一次同样的校验命令；不要忽略错误直接宣布完成。"
            )
    elif code in {"EDITOR_COMMAND_TIMEOUT", "EDITOR_COMMAND_FAILED"}:
        hint = (
            "编辑器命令没有正常返回，通常是编辑器正忙或场景处于导入中。"
            "请改用 file.read / file.list 完成任务；确需编辑器操作时，先完成其它步骤再重试一次。"
        )
    elif code == "FILE_INVALID_CONTENT":
        hint = (
            "写入内容结构不完整，文件未被修改。请先 file.read 读取原文件，"
            "按提示补齐括号或引号后再重试；修改 .tscn/.tres 时每个 [ 节点头都必须以 ] 结尾。"
        )
    elif code == "COMMAND_EXECUTION_FAILED":
        hint = (
            "命令无法启动：本机没有找到可执行文件（常见于未安装 Godot 或 git）。"
            "不要重复执行该命令；请改用 file.read / file.list 检查文件内容，"
            "需要执行校验时可提示用户在 GODOT_BIN 环境变量中配置 Godot 路径。"
        )
    elif code == "COMMAND_TIMEOUT":
        hint = (
            "命令执行超时。请缩小检查范围（例如只校验单个脚本），或改用 file.read "
            "检查文件内容，不要反复执行同一条命令。"
        )
    return f"工具 {tool_name} 执行失败（{code}）：{message}\n{hint}"


def _parse_recovery_message(exc: AppError, content: str | None) -> str:
    """解析失败后回灌给模型的纠错提示，明确要求只输出 JSON 对象。"""

    return (
        f"你的上一条回复不是可执行的 Agent Action，解析错误：{exc.message}。\n"
        f"上一条回复（截断）：\n{_preview(content)}\n\n"
        "请严格只输出一个 JSON 对象：第一个字符是 {，最后一个字符是 }，"
        "不要包含解释、Markdown 代码块或任何 JSON 之外的文本。"
        "action 只能是 EXECUTE_TOOL、CREATE_PLAN、UPDATE_PLAN、COMPLETE_EXECUTION、"
        "FAIL_EXECUTION、REQUEST_USER_INPUT、REQUEST_APPROVAL、ANALYZE、REPORT_PROGRESS 之一。\n"
        "当 action 为 CREATE_PLAN / UPDATE_PLAN 时，steps 的每一项必须包含 "
        "type 与 description；type 只能是 ANALYSIS、PLANNING、TOOL_EXECUTION、"
        "VERIFICATION、APPROVAL、USER_INPUT、REPORT、COMPLETION 之一，不要输出 status。\n"
        '示例：{"action":"UPDATE_PLAN","steps":[{"type":"ANALYSIS",'
        '"description":"<本步要做的具体事情>"}]}（示例是占位符，请替换为真实内容；'
        "UPDATE_PLAN 可省略 objective）"
    )


def _plan_progress_text(objective: str, steps: Sequence[StepView]) -> str:
    """把计划与各步骤状态整理成模型可读的待办清单。"""

    lines = [f"当前计划「{objective}」进度："]
    for step in steps:
        lines.append(
            f"- 第 {step.step_number} 步（{step.step_type}，状态 {step.status}）：{step.description}"
        )
    return "\n".join(lines)


def _plan_failure_feedback(action: str, exc: AppError) -> str:
    """计划创建/更新失败时回灌纠错提示，避免一处参数错误直接终止整轮。"""

    return (
        f"{action} 没有成功（{exc.code}）：{exc.message}\n"
        "这不是任务失败。请修正计划参数后重新输出一个 JSON 动作：\n"
        "- steps 必须是非空数组，每项包含 type 与 description，不要输出 status 字段；\n"
        "- type 只能是 ANALYSIS、PLANNING、TOOL_EXECUTION、VERIFICATION、APPROVAL、"
        "USER_INPUT、REPORT、COMPLETION 之一；\n"
        "- dependencies 只能指向序号更小的 Step（序号从 1 开始）。\n"
        "UPDATE_PLAN 会重建整个计划并把所有步骤重置为待执行，"
        "只用于确实需要调整计划内容；单纯汇报进度请改用 REPORT_PROGRESS。\n"
        "当前没有活动计划时，请改用 CREATE_PLAN 并显式提供 objective。"
    )


def _trim_history(messages: list[ModelMessage]) -> tuple[ModelMessage, ...]:
    """超出字符预算时从最早的消息开始丢弃，避免上下文无限增长。"""

    total = sum(len(message.text()) for message in messages)
    start = 0
    while total > _MAX_HISTORY_CHARS and start < len(messages):
        total -= len(messages[start].text())
        start += 1
    return tuple(messages[start:])


class AgentExecutionLoop:
    def __init__(
        self,
        *,
        instances: AgentInstanceService,
        lifecycle: AgentLifecycleService,
        executions: AgentExecutionService,
        events: AgentEventService,
        planning: PlanningService,
        context: AgentContextBindingService,
        models: AgentModelBindingService,
        tools: AgentToolBindingService,
        budget: BudgetManager,
        checkpoints: CheckpointService,
        parser: AgentResponseParser | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._instances = instances
        self._lifecycle = lifecycle
        self._executions = executions
        self._events = events
        self._planning = planning
        self._context = context
        self._models = models
        self._tools = tools
        self._budget = budget
        self._checkpoints = checkpoints
        self._parser = parser or AgentResponseParser()
        self._clock = clock

    async def run(
        self,
        instance_id: str,
        *,
        max_iterations: int | None = None,
        approval_id: str | None = None,
        changeset_id: str | None = None,
        resume_pending: bool = False,
        pending_error: Mapping[str, str] | None = None,
        budget_override: Mapping[str, Any] | None = None,
    ) -> LoopResult:
        instance = await self._instances.get(instance_id)
        if instance.status in INSTANCE_TERMINAL_STATUSES:
            latest = await self._executions.latest_for_instance(instance_id)
            return LoopResult(
                instance_id=instance_id,
                execution_id=latest.execution_id if latest is not None else "",
                status=instance.status,
                iterations=0,
                reason=instance.termination_reason,
            )
        if instance.status == INSTANCE_CREATED:
            instance = await self._lifecycle.initialize(instance_id)
        if instance.status == INSTANCE_READY:
            instance = await self._lifecycle.start(instance_id)
        if instance.status != INSTANCE_RUNNING:
            raise AgentStateInvalid(
                "当前状态不能执行 Agent",
                details={"instance_id": instance_id, "status": instance.status},
            )

        snapshot = await self._instances.get_snapshot(instance_id)
        execution = await self._executions.start_execution(instance)
        try:
            bundle = await self._context.build(instance, snapshot)
            bound = await self._models.resolve(snapshot, context_size=bundle.token_estimate)
            tool_definitions = await self._tools.definitions(snapshot)
        except AppError as exc:
            return await self._fail(instance, execution, exc.code, 0)

        limits = {**_DEFAULT_LIMITS, **dict(snapshot.budget)}
        if budget_override:
            limits.update(
                {key: value for key, value in budget_override.items() if value is not None}
            )
        if max_iterations is not None:
            limits["max_iterations"] = max_iterations
        tracker = await self._budget.load(execution.execution_id, limits)
        token_checkpoint_interval = int(limits.get("token_checkpoint_interval") or 0)
        next_token_checkpoint = token_checkpoint_interval
        started_at = execution.started_at or self._clock()

        iterations = 0
        parse_recoveries = 0
        state = _RunState()
        pending_approval = approval_id
        history: list[ModelMessage] = []
        if execution.execution_number > 1:
            # 恢复执行时把上一条 Execution 的活动计划接续过来，保证计划归属、
            # Checkpoint 与后续 Step 推进都落在当前 Execution 上。
            await self._planning.adopt_active_plan(instance.instance_id, execution.execution_id)
            history = await self._restore_history(instance)
        if pending_error is not None:
            # 审批/变更集准备阶段发现参数不合法（如路径为空、目标不存在）时，
            # 把错误回灌给模型纠正，而不是直接终止整轮。
            await self._replay_pending_error(
                instance=instance,
                snapshot=snapshot,
                execution=execution,
                state=state,
                history=history,
                code=str(pending_error.get("code") or "INVALID_REQUEST"),
                message=str(pending_error.get("message") or "工具参数无效"),
            )
            pending_approval = None
            changeset_id = None
        elif resume_pending:
            replay = await self._replay_pending_action(
                instance,
                snapshot,
                execution,
                iterations,
                tracker,
                approval_id=approval_id,
                changeset_id=changeset_id,
                history=history,
                state=state,
            )
            if replay is not None:
                return replay
            pending_approval = None
            # 已批准的变更集只覆盖当前待执行动作，不能继续作用于后续动作，
            # 否则一次审批会静默放行同一回合内的其它写入。
            changeset_id = None
        while True:
            current = await self._instances.get(instance_id)
            if current.status in _INTERRUPTED_STATUSES:
                return LoopResult(
                    instance_id,
                    execution.execution_id,
                    current.status,
                    iterations,
                    "INSTANCE_INTERRUPTED",
                )
            try:
                iteration_slot = tracker.reserve("iterations")
                model_slot = tracker.reserve("model_calls")
            except AgentBudgetExceeded as exc:
                return await self._budget_exceeded(
                    instance, execution, tracker, exc.details, iterations
                )
            tracker.settle(iteration_slot)
            tracker.settle(model_slot)
            iterations += 1
            try:
                tracker.check_elapsed((self._clock() - started_at).total_seconds())
            except AgentBudgetExceeded as exc:
                return await self._budget_exceeded(
                    instance, execution, tracker, exc.details, iterations
                )
            await self._budget.persist(execution.execution_id, tracker)

            await self._events.append(
                instance_id,
                EVENT_MODEL_REQUEST_STARTED,
                payload={"model_id": bound.model_id, "iteration": iterations},
                execution_id=execution.execution_id,
            )
            try:
                response = await self._models.generate(
                    instance=instance,
                    snapshot=snapshot,
                    bound=bound,
                    bundle=bundle,
                    tools=tool_definitions,
                    history=_trim_history(history),
                )
            except ModelRequestUnknown:
                await self._events.append(
                    instance_id,
                    EVENT_MODEL_REQUEST_COMPLETED,
                    payload={"status": REQUEST_UNKNOWN, "iteration": iterations},
                    execution_id=execution.execution_id,
                )
                return await self._unknown(instance, execution, "MODEL_REQUEST_UNKNOWN", iterations)
            except ModelCallFailed as exc:
                await self._events.append(
                    instance_id,
                    EVENT_MODEL_REQUEST_COMPLETED,
                    payload={"status": "FAILED", "iteration": iterations},
                    execution_id=execution.execution_id,
                )
                return await self._fail(instance, execution, exc.code, iterations)
            except AppError as exc:
                await self._events.append(
                    instance_id,
                    EVENT_MODEL_REQUEST_COMPLETED,
                    payload={"status": "FAILED", "iteration": iterations},
                    execution_id=execution.execution_id,
                )
                return await self._fail(instance, execution, exc.code, iterations)

            await self._events.append(
                instance_id,
                EVENT_MODEL_REQUEST_COMPLETED,
                payload={
                    "status": response.status,
                    "model_request_id": response.request_id,
                    "finish_reason": response.finish_reason,
                    "iteration": iterations,
                },
                execution_id=execution.execution_id,
            )
            if response.usage is not None:
                if response.usage.input_tokens:
                    tracker.record("input_tokens", response.usage.input_tokens)
                if response.usage.output_tokens:
                    tracker.record("output_tokens", response.usage.output_tokens)
                cost = _usage_cost(response.usage, bound)
                if cost:
                    tracker.record("cost", cost)
                await self._budget.persist(execution.execution_id, tracker)
                exceeded = tracker.exceeded()
                if exceeded is not None:
                    return await self._budget_exceeded(
                        instance, execution, tracker, exceeded, iterations
                    )
                total_tokens = tracker.used("input_tokens") + tracker.used("output_tokens")
                if token_checkpoint_interval > 0 and total_tokens >= next_token_checkpoint:
                    next_token_checkpoint = total_tokens + token_checkpoint_interval
                    await self._events.append(
                        instance.instance_id,
                        EVENT_APPROVAL_REQUESTED,
                        payload={
                            "source": "TOKEN_CHECKPOINT",
                            "reason": (f"已累计使用约 {total_tokens} tokens，是否继续执行？"),
                            "usage_tokens": total_tokens,
                            "iteration": iterations,
                        },
                        execution_id=execution.execution_id,
                    )
                    await self._wait_for_approval(instance, execution, pending_action=None)
                    return LoopResult(
                        instance.instance_id,
                        execution.execution_id,
                        _LOOP_WAITING_APPROVAL,
                        iterations,
                        "TOKEN_CHECKPOINT",
                    )
            if response.status == REQUEST_UNKNOWN:
                return await self._unknown(instance, execution, "MODEL_REQUEST_UNKNOWN", iterations)
            if response.status != REQUEST_SUCCEEDED:
                return await self._fail(instance, execution, f"MODEL_{response.status}", iterations)

            try:
                action = self._parser.parse(response)
            except AppError as exc:
                recoverable = parse_recoveries < _MAX_PARSE_RECOVERIES
                await self._record_parse_failure(
                    instance, execution, exc, response, iterations, recoverable=recoverable
                )
                if not recoverable:
                    return await self._fail(instance, execution, exc.code, iterations)
                parse_recoveries += 1
                history.append(
                    ModelMessage(
                        role=MESSAGE_USER,
                        content=(TextPart(text=_parse_recovery_message(exc, response.content)),),
                    )
                )
                await self._checkpoint(instance.instance_id, execution.execution_id, "PARSE_RETRY")
                continue
            parse_recoveries = 0

            raw_action = (response.content or "").strip()
            if raw_action:
                history.append(
                    ModelMessage(
                        role=MESSAGE_ASSISTANT,
                        content=(TextPart(text=raw_action),),
                    )
                )

            pending_approval, outcome = await self._dispatch(
                instance,
                snapshot,
                execution,
                action,
                iterations,
                tracker,
                pending_approval,
                changeset_id=changeset_id,
                history=history,
                state=state,
            )
            await self._budget.persist(execution.execution_id, tracker)
            if outcome is not None:
                return outcome
            await self._checkpoint(
                instance.instance_id, execution.execution_id, "ITERATION_COMPLETED"
            )

    # ---- 恢复执行时重建对话历史 ----

    async def _restore_history(self, instance: InstanceView) -> list[ModelMessage]:
        """从历史事件与工具执行记录重建对话，避免恢复后重复劳动。

        新的 Execution 不继承上一轮的内存历史，因此按 Instance 的事件流
        取最近的已成功工具调用，还原成「动作 + 结果」消息对。
        """

        last = await self._events.last_sequence(instance.instance_id)
        events = await self._events.list_after(
            instance.instance_id,
            after_sequence=max(0, last - 400),
            limit=400,
        )
        restored: list[ModelMessage] = []
        for event in events:
            if event.event_type != EVENT_TOOL_REQUEST_COMPLETED:
                continue
            payload = event.payload
            if payload.get("status") != "SUCCEEDED":
                continue
            execution_id = payload.get("tool_execution_id")
            if not isinstance(execution_id, str) or not execution_id:
                continue
            try:
                result = await self._tools.result(execution_id)
            except AppError:
                continue
            action_text = json.dumps(
                {
                    "action": ACTION_EXECUTE_TOOL,
                    "tool": result.tool_name,
                    "input": result.input,
                },
                ensure_ascii=False,
                default=str,
            )
            restored.append(
                ModelMessage(role=MESSAGE_ASSISTANT, content=(TextPart(text=action_text),))
            )
            restored.append(
                ModelMessage(
                    role=MESSAGE_USER,
                    content=(TextPart(text=_tool_feedback(result.tool_name, result.output)),),
                )
            )
        restored = restored[-_MAX_RESTORED_TOOL_RESULTS * 2 :]
        # 上一轮如果以「等待用户补充信息」结束，追问文本要带回下一轮历史，
        # 否则模型只看到用户的新消息，无法理解自己此前问过什么。
        checkpoint = await self._checkpoints.latest(instance.instance_id)
        pending = checkpoint.state.get("pending_action") if checkpoint is not None else None
        if isinstance(pending, Mapping):
            question = str(pending.get("question") or "").strip()
            if question:
                restored.append(
                    ModelMessage(
                        role=MESSAGE_ASSISTANT,
                        content=(TextPart(text=question),),
                    )
                )
        # 恢复执行时把活动计划的剩余步骤补回上下文，
        # 否则模型只看到「已执行过的动作」，会误以为任务已完成而提前收尾。
        active = await self._planning.latest_active_plan_for_instance(instance.instance_id)
        if active is not None:
            remaining = [step for step in active.steps if step.status not in STEP_TERMINAL_STATUSES]
            if remaining:
                restored.append(
                    ModelMessage(
                        role=MESSAGE_USER,
                        content=(
                            TextPart(
                                text=(
                                    "上次执行因等待审批或断点而中断。请继续完成以下计划，"
                                    "在全部步骤完成前不要调用 COMPLETE_EXECUTION：\n"
                                    + _plan_progress_text(active.objective, remaining)
                                )
                            ),
                        ),
                    )
                )
        return restored

    # ---- 审批后按 Checkpoint 重放待执行动作 ----

    async def _replay_pending_action(
        self,
        instance: InstanceView,
        snapshot: ConfigSnapshotView,
        execution: ExecutionView,
        iterations: int,
        tracker: BudgetTracker,
        *,
        approval_id: str | None,
        changeset_id: str | None,
        history: list[ModelMessage] | None = None,
        state: _RunState | None = None,
    ) -> LoopResult | None:
        """审批通过后直接重放待执行动作，避免重新询问模型造成动作漂移。"""

        checkpoint = await self._checkpoints.latest(instance.instance_id)
        pending = checkpoint.state.get("pending_action") if checkpoint is not None else None
        if not isinstance(pending, Mapping) or not pending.get("tool_id"):
            return None
        action = AgentAction(
            action_type=ACTION_EXECUTE_TOOL,
            payload={
                "tool": pending.get("tool_id"),
                "input": dict(pending.get("input") or {}),
                "resource_scope": list(pending.get("resource_scope") or ()),
            },
        )
        _, outcome = await self._dispatch(
            instance,
            snapshot,
            execution,
            action,
            iterations,
            tracker,
            approval_id,
            changeset_id=changeset_id,
            history=history,
            state=state,
        )
        await self._budget.persist(execution.execution_id, tracker)
        if outcome is None:
            await self._checkpoint(
                instance.instance_id, execution.execution_id, "RESUME_ACTION_COMPLETED"
            )
        return outcome

    async def _replay_pending_error(
        self,
        *,
        instance: InstanceView,
        snapshot: ConfigSnapshotView,
        execution: ExecutionView,
        state: _RunState | None,
        history: list[ModelMessage] | None,
        code: str,
        message: str,
    ) -> None:
        """审批准备失败时，把待执行动作的错误当作可恢复工具失败回灌给模型。"""

        checkpoint = await self._checkpoints.latest(instance.instance_id)
        pending = checkpoint.state.get("pending_action") if checkpoint is not None else None
        tool_name = "工具"
        if isinstance(pending, Mapping):
            tool_name = str(pending.get("tool_name") or pending.get("tool_id") or tool_name)
        await self._feed_tool_failure(
            instance,
            snapshot,
            execution,
            state,
            history,
            tool_name,
            code,
            message,
        )
        await self._checkpoint(instance.instance_id, execution.execution_id, "RESUME_PENDING_ERROR")

    # ---- Action 分派 ----

    async def _dispatch(
        self,
        instance: InstanceView,
        snapshot: ConfigSnapshotView,
        execution: ExecutionView,
        action: AgentAction,
        iterations: int,
        tracker: BudgetTracker,
        pending_approval: str | None,
        *,
        changeset_id: str | None = None,
        history: list[ModelMessage] | None = None,
        state: _RunState | None = None,
    ) -> tuple[str | None, LoopResult | None]:
        kind = action.action_type
        if kind == ACTION_EXECUTE_TOOL:
            outcome = await self._execute_tool(
                instance,
                snapshot,
                execution,
                action,
                iterations,
                tracker,
                pending_approval,
                changeset_id=changeset_id,
                history=history,
                state=state,
            )
            return None, outcome
        if kind in {ACTION_CREATE_PLAN, ACTION_UPDATE_PLAN}:
            try:
                supersedes = None
                objective = action.payload.get("objective")
                if kind == ACTION_UPDATE_PLAN:
                    active = await self._planning.active_plan(execution.execution_id)
                    supersedes = active.plan_id if active is not None else None
                    if objective is None and active is not None:
                        # UPDATE_PLAN 省略 objective 时沿用当前活动计划目标。
                        objective = active.objective
                created = await self._planning.create_plan(
                    instance_id=instance.instance_id,
                    execution_id=execution.execution_id,
                    objective=objective or "",
                    steps=action.payload["steps"],
                    supersedes_plan_id=supersedes,
                )
            except AppError as exc:
                # 计划参数不合法（如 Step 说明缺失、依赖越界）属于模型可自行纠正的错误，
                # 回灌纠错提示并允许有限次重试，而不是直接把整轮判定为失败。
                if (
                    state is not None
                    and history is not None
                    and state.plan_failures < _MAX_PLAN_FAILURES
                ):
                    state.plan_failures += 1
                    _logger.warning(
                        "plan_action_recoverable_failure instance_id=%s execution_id=%s "
                        "action=%s code=%s message=%s consecutive=%s",
                        instance.instance_id,
                        execution.execution_id,
                        kind,
                        exc.code,
                        exc.message,
                        state.plan_failures,
                    )
                    history.append(
                        ModelMessage(
                            role=MESSAGE_USER,
                            content=(TextPart(text=_plan_failure_feedback(kind, exc)),),
                        )
                    )
                    return pending_approval, None
                return pending_approval, await self._fail(instance, execution, exc.code, iterations)
            if state is not None:
                state.plan_failures = 0
            if history is not None:
                history.append(
                    ModelMessage(
                        role=MESSAGE_USER,
                        content=(
                            TextPart(
                                text=(
                                    "计划已创建，请继续执行下一步。\n"
                                    + _plan_progress_text(created.objective, created.steps)
                                )
                            ),
                        ),
                    )
                )
            return pending_approval, None
        if kind == ACTION_COMPLETE_EXECUTION:
            blocking = await self._planning.blocking_steps(execution.execution_id)
            if (
                blocking
                and state is not None
                and history is not None
                and state.complete_recoveries < _MAX_COMPLETE_RECOVERIES
            ):
                # 模型在计划未完成时抢先宣布完成：回灌剩余步骤让它继续，
                # 而不是直接把整轮判定为 INCOMPLETE_PLAN 失败。
                state.complete_recoveries += 1
                active = await self._planning.active_plan(execution.execution_id)
                objective = active.objective if active is not None else ""
                history.append(
                    ModelMessage(
                        role=MESSAGE_USER,
                        content=(
                            TextPart(
                                text=(
                                    "任务尚未完成，不能调用 COMPLETE_EXECUTION。"
                                    "请继续执行以下未完成步骤：\n"
                                    + _plan_progress_text(objective, blocking)
                                )
                            ),
                        ),
                    )
                )
                return pending_approval, None
            return pending_approval, await self._complete(instance, execution, action, iterations)
        if kind == ACTION_FAIL_EXECUTION:
            return pending_approval, await self._fail(
                instance, execution, str(action.payload["reason"]), iterations
            )
        if kind == ACTION_REQUEST_APPROVAL:
            await self._events.append(
                instance.instance_id,
                EVENT_APPROVAL_REQUESTED,
                payload={"reason": action.payload.get("reason"), "source": "AGENT"},
                execution_id=execution.execution_id,
            )
            await self._wait_for_approval(instance, execution, pending_action=None)
            return pending_approval, LoopResult(
                instance.instance_id,
                execution.execution_id,
                _LOOP_WAITING_APPROVAL,
                iterations,
                "AGENT_REQUESTED_APPROVAL",
            )
        if kind == ACTION_REQUEST_USER_INPUT:
            question = str(action.payload.get("question") or "").strip()
            await self._wait_for_input(instance, execution, question=question or None)
            return pending_approval, LoopResult(
                instance.instance_id,
                execution.execution_id,
                _LOOP_WAITING_INPUT,
                iterations,
                "AGENT_REQUESTED_USER_INPUT",
                detail=question or None,
            )
        if kind in {ACTION_ANALYZE, ACTION_REPORT_PROGRESS}:
            text = str(action.payload.get("summary") or "").strip()
            if text:
                await self._events.append(
                    instance.instance_id,
                    EVENT_PROGRESS,
                    payload={"text": text, "kind": kind},
                    execution_id=execution.execution_id,
                )
            return pending_approval, None
        return pending_approval, await self._fail(
            instance, execution, "UNSUPPORTED_ACTION", iterations
        )

    async def _execute_tool(
        self,
        instance: InstanceView,
        snapshot: ConfigSnapshotView,
        execution: ExecutionView,
        action: AgentAction,
        iterations: int,
        tracker: BudgetTracker,
        pending_approval: str | None,
        *,
        changeset_id: str | None = None,
        history: list[ModelMessage] | None = None,
        state: _RunState | None = None,
    ) -> LoopResult | None:
        try:
            tool = await self._tools.resolve(snapshot, str(action.payload["tool"]))
        except AppError as exc:
            # 模型引用了不可用工具（如臆造的 file.edit）时，回灌可用工具提示，
            # 让模型改用白名单内的工具继续，而不是整轮直接失败。
            if self._can_recover_tool_failure(exc.code, state, history):
                await self._feed_tool_failure(
                    instance,
                    snapshot,
                    execution,
                    state,
                    history,
                    str(action.payload.get("tool", "")),
                    exc.code,
                    exc.message,
                    details=exc.details,
                )
                return None
            return await self._fail(instance, execution, exc.code, iterations)

        tool_input = dict(action.payload.get("input", {}))
        resource_scope = tuple(action.payload.get("resource_scope", ()))
        if not resource_scope:
            resource_scope = _derive_resource_scope(tool, tool_input)
        try:
            # 必须先校验参数再进入审批：否则空路径等非法输入会先生成变更集，
            # 在审批准备阶段失败，模型得不到纠正机会。
            await self._tools.validate_input(tool, tool_input)
        except AppError as exc:
            if self._can_recover_tool_failure(exc.code, state, history):
                await self._feed_tool_failure(
                    instance,
                    snapshot,
                    execution,
                    state,
                    history,
                    tool.name,
                    exc.code,
                    exc.message,
                    details=exc.details,
                )
                return None
            return await self._fail(instance, execution, exc.code, iterations)

        assessment = self._tools.assess(tool)
        needs_approval = assessment.approval_required or (
            assessment.changeset_required and not changeset_id
        )
        if needs_approval and not pending_approval:
            await self._events.append(
                instance.instance_id,
                EVENT_APPROVAL_REQUESTED,
                payload={
                    "tool_id": tool.tool_id,
                    "risk_level": assessment.level,
                    "reason": "RISK_APPROVAL_REQUIRED"
                    if assessment.approval_required
                    else "CHANGESET_APPROVAL_REQUIRED",
                },
                execution_id=execution.execution_id,
            )
            await self._wait_for_approval(
                instance,
                execution,
                pending_action={
                    "tool_id": tool.tool_id,
                    "tool_name": tool.name,
                    "tool_version": getattr(tool, "version", None),
                    "input": tool_input,
                    "resource_scope": list(resource_scope),
                },
            )
            return LoopResult(
                instance.instance_id,
                execution.execution_id,
                _LOOP_WAITING_APPROVAL,
                iterations,
                "APPROVAL_REQUIRED",
            )

        try:
            tool_slot = tracker.reserve("tool_calls")
        except AgentBudgetExceeded as exc:
            return await self._budget_exceeded(
                instance, execution, tracker, exc.details, iterations
            )
        tracker.settle(tool_slot)
        await self._budget.persist(execution.execution_id, tracker)

        step = None
        plan = await self._planning.active_plan(execution.execution_id)
        if plan is not None:
            step = await self._planning.next_runnable_step(plan.plan_id)
            if step is not None and step.status == STEP_READY:
                step = await self._planning.start_step(step.step_id)

        await self._events.append(
            instance.instance_id,
            EVENT_TOOL_REQUEST_STARTED,
            payload={"tool_id": tool.tool_id, "tool_name": tool.name},
            execution_id=execution.execution_id,
        )
        approval_id = pending_approval or action.payload.get("approval_id")
        try:
            result = await self._tools.execute(
                instance=instance,
                snapshot=snapshot,
                tool=tool,
                tool_input=tool_input,
                resource_scope=resource_scope,
                approval_id=approval_id,
                changeset_id=changeset_id,
                idempotency_key=f"{execution.execution_id}:{iterations}",
            )
        except AppError as exc:
            await self._events.append(
                instance.instance_id,
                EVENT_TOOL_REQUEST_COMPLETED,
                payload={
                    "tool_id": tool.tool_id,
                    "status": "REJECTED",
                    "error": exc.message,
                    "error_code": exc.code,
                },
                execution_id=execution.execution_id,
            )
            if self._can_recover_tool_failure(exc.code, state, history):
                # 可恢复失败不把 Step 置为 FAILED：模型重试成功后会继续推进同一个 Step。
                await self._feed_tool_failure(
                    instance,
                    snapshot,
                    execution,
                    state,
                    history,
                    tool.name,
                    exc.code,
                    exc.message,
                    details=exc.details,
                )
                return None
            if step is not None:
                await self._planning.fail_step(step.step_id, reason=exc.code)
            return await self._fail(instance, execution, exc.code, iterations)

        error = result.error or {}
        error_code = str(error.get("code") or f"TOOL_{result.status}")
        error_message = str(error.get("message") or "")
        await self._events.append(
            instance.instance_id,
            EVENT_TOOL_REQUEST_COMPLETED,
            payload={
                "tool_id": tool.tool_id,
                "status": result.status,
                "tool_execution_id": result.execution_id,
                "reused": result.reused,
                "error": error_message or None,
                "error_code": error_code if result.status != EXECUTION_SUCCEEDED else None,
            },
            execution_id=execution.execution_id,
        )

        if result.status in (EXECUTION_UNKNOWN, EXECUTION_TIMEOUT):
            # UNKNOWN 与 TIMEOUT 都表示外部副作用状态未知：不得判定为 FAILED 让上层重跑。
            reason = (
                "TOOL_EXECUTION_UNKNOWN"
                if result.status == EXECUTION_UNKNOWN
                else "TOOL_EXECUTION_TIMEOUT"
            )
            if step is not None:
                await self._planning.fail_step(step.step_id, reason=reason)
            return await self._unknown(instance, execution, reason, iterations)
        if result.status != EXECUTION_SUCCEEDED:
            if self._can_recover_tool_failure(error_code, state, history):
                await self._feed_tool_failure(
                    instance,
                    snapshot,
                    execution,
                    state,
                    history,
                    tool.name,
                    error_code,
                    error_message or result.status,
                )
                return None
            if step is not None:
                await self._planning.fail_step(step.step_id, reason=error_code)
            reason = error_code if result.status == EXECUTION_FAILED else f"TOOL_{result.status}"
            return await self._fail(instance, execution, reason, iterations)
        if state is not None:
            state.tool_failures = 0
        if step is not None:
            await self._planning.complete_step(
                step.step_id,
                output_reference=result.execution_id,
                tool_execution_id=result.execution_id,
            )
        if history is not None:
            history.append(
                ModelMessage(
                    role=MESSAGE_USER,
                    content=(TextPart(text=_tool_feedback(tool.name, result.output)),),
                )
            )
        return None

    @staticmethod
    def _can_recover_tool_failure(
        code: str,
        state: _RunState | None,
        history: list[ModelMessage] | None,
    ) -> bool:
        """仅对可恢复错误、且连续失败未超限时回灌给模型。"""

        limit = (
            _MAX_NOT_FOUND_FAILURES
            if code in {"FILE_NOT_FOUND", "NODE_NOT_FOUND", "SCENE_UNAVAILABLE"}
            else _MAX_TOOL_FAILURES
        )
        return (
            state is not None
            and history is not None
            and code in _RECOVERABLE_TOOL_ERRORS
            and state.tool_failures + 1 < limit
        )

    async def _feed_tool_failure(
        self,
        instance: InstanceView,
        snapshot: ConfigSnapshotView,
        execution: ExecutionView,
        state: _RunState | None,
        history: list[ModelMessage] | None,
        tool_name: str,
        code: str,
        message: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if state is None or history is None:
            return
        state.tool_failures += 1
        _logger.warning(
            "tool_execution_recoverable_failure instance_id=%s execution_id=%s tool=%s "
            "code=%s message=%s consecutive=%s",
            instance.instance_id,
            execution.execution_id,
            tool_name,
            code,
            message,
            state.tool_failures,
        )
        root_listing = ""
        if code == "FILE_NOT_FOUND":
            root_listing = await self._root_directory_listing(instance, snapshot, execution, state)
        history.append(
            ModelMessage(
                role=MESSAGE_USER,
                content=(
                    TextPart(
                        text=_tool_failure_feedback(
                            tool_name,
                            code,
                            message,
                            root_listing=root_listing,
                            details=details,
                        )
                    ),
                ),
            )
        )

    async def _root_directory_listing(
        self,
        instance: InstanceView,
        snapshot: ConfigSnapshotView,
        execution: ExecutionView,
        state: _RunState,
    ) -> str:
        """FILE_NOT_FOUND 时尝试列出 res:// 根目录，直接把真实结构交给模型。"""

        try:
            tool = await self._tools.resolve(snapshot, "file.list")
            result = await self._tools.execute(
                instance=instance,
                snapshot=snapshot,
                tool=tool,
                tool_input={"path": "res://", "recursive": False},
                resource_scope=("file:res://",),
                approval_id=None,
                changeset_id=None,
                idempotency_key=(f"{execution.execution_id}:root-list:{state.tool_failures}"),
            )
        except Exception:
            _logger.warning(
                "root_directory_listing_failed execution_id=%s",
                execution.execution_id,
                exc_info=True,
            )
            return ""
        if result.status != EXECUTION_SUCCEEDED or not result.output:
            return ""
        text = json.dumps(result.output, ensure_ascii=False, default=str)
        if len(text) > _MAX_TOOL_FEEDBACK_CHARS:
            text = text[:_MAX_TOOL_FEEDBACK_CHARS] + "...(结果过长已截断)"
        return text

    async def _complete(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        action: AgentAction,
        iterations: int,
    ) -> LoopResult:
        blocking = await self._planning.blocking_steps(execution.execution_id)
        plan = await self._planning.active_plan(execution.execution_id)
        if blocking:
            return await self._fail(instance, execution, "INCOMPLETE_PLAN", iterations)
        if plan is not None:
            try:
                await self._planning.complete_plan(plan.plan_id)
            except AppError as exc:
                return await self._fail(instance, execution, exc.code, iterations)
        reason = action.payload.get("summary") or "AGENT_COMPLETED"
        await self._executions.complete(execution.execution_id, reason=reason)
        completed = await self._lifecycle.complete(instance.instance_id, reason=reason)
        await self._checkpoint(instance.instance_id, execution.execution_id, "COMPLETED")
        return LoopResult(
            completed.instance_id,
            execution.execution_id,
            _LOOP_COMPLETED,
            iterations,
            reason,
        )

    # ---- 状态收尾 ----

    async def _wait_for_approval(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        *,
        pending_action: dict | None,
    ) -> None:
        await self._executions.wait_for_approval(execution.execution_id)
        await self._lifecycle.transition(instance.instance_id, INSTANCE_WAITING_APPROVAL)
        await self._checkpoint(
            instance.instance_id,
            execution.execution_id,
            "WAITING_APPROVAL",
            pending_action=pending_action,
        )

    async def _wait_for_input(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        *,
        question: str | None = None,
    ) -> None:
        await self._executions.wait_for_input(execution.execution_id)
        await self._lifecycle.transition(instance.instance_id, INSTANCE_WAITING_INPUT)
        await self._checkpoint(
            instance.instance_id,
            execution.execution_id,
            "WAITING_INPUT",
            pending_action={"question": question} if question else None,
        )

    async def _record_parse_failure(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        exc: AppError,
        response: ModelResponse,
        iterations: int,
        *,
        recoverable: bool,
    ) -> None:
        """把解析失败原文（截断）落库并写日志，便于事后定位模型输出问题。"""

        content = response.content or ""
        payload = {
            "error_code": exc.code,
            "message": exc.message,
            "details": dict(exc.details or {}),
            "iteration": iterations,
            "recoverable": recoverable,
            "model_request_id": response.request_id,
            "finish_reason": response.finish_reason,
            "content_chars": len(content),
            "content_preview": _preview(content),
        }
        _logger.warning(
            "agent_action_parse_failed instance_id=%s execution_id=%s iteration=%s "
            "recoverable=%s code=%s message=%s content_chars=%s preview=%r",
            instance.instance_id,
            execution.execution_id,
            iterations,
            recoverable,
            exc.code,
            exc.message,
            len(content),
            _preview(content),
        )
        try:
            await self._events.append(
                instance.instance_id,
                EVENT_ACTION_PARSE_FAILED,
                payload=payload,
                execution_id=execution.execution_id,
            )
        except AppError:
            # 事件写入失败不能掩盖主流程；日志已保留可观测信息。
            pass

    async def _fail(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        reason: str,
        iterations: int,
    ) -> LoopResult:
        await self._safe(self._executions.fail(execution.execution_id, reason=reason))
        await self._safe(self._lifecycle.fail(instance.instance_id, reason=reason))
        await self._checkpoint(instance.instance_id, execution.execution_id, "FAILED")
        return LoopResult(
            instance.instance_id, execution.execution_id, _LOOP_FAILED, iterations, reason
        )

    async def _unknown(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        reason: str,
        iterations: int,
    ) -> LoopResult:
        await self._safe(self._executions.mark_unknown(execution.execution_id, reason=reason))
        await self._safe(self._lifecycle.mark_unknown(instance.instance_id, reason=reason))
        await self._checkpoint(instance.instance_id, execution.execution_id, "UNKNOWN")
        return LoopResult(
            instance.instance_id,
            execution.execution_id,
            _LOOP_UNKNOWN,
            iterations,
            reason,
        )

    async def _budget_exceeded(
        self,
        instance: InstanceView,
        execution: ExecutionView,
        tracker: BudgetTracker,
        detail: dict | None,
        iterations: int,
    ) -> LoopResult:
        await self._budget.persist(execution.execution_id, tracker)
        await self._events.append(
            instance.instance_id,
            EVENT_BUDGET_EXCEEDED,
            payload={
                "detail": detail,
                "policy": tracker.on_exceed,
                "iteration": iterations,
            },
            execution_id=execution.execution_id,
        )
        if tracker.on_exceed == BUDGET_EXCEED_PAUSE:
            await self._checkpoint(instance.instance_id, execution.execution_id, "BUDGET_EXCEEDED")
            await self._safe(
                self._executions.transition(
                    execution.execution_id, EXECUTION_PAUSED, reason="BUDGET_EXCEEDED"
                )
            )
            await self._safe(self._lifecycle.pause(instance.instance_id))
            return LoopResult(
                instance.instance_id,
                execution.execution_id,
                _LOOP_PAUSED,
                iterations,
                "BUDGET_EXCEEDED",
            )
        if tracker.on_exceed == BUDGET_EXCEED_WAITING_INPUT:
            await self._checkpoint(instance.instance_id, execution.execution_id, "BUDGET_EXCEEDED")
            await self._safe(self._executions.wait_for_input(execution.execution_id))
            await self._safe(
                self._lifecycle.transition(instance.instance_id, INSTANCE_WAITING_INPUT)
            )
            return LoopResult(
                instance.instance_id,
                execution.execution_id,
                _LOOP_WAITING_INPUT,
                iterations,
                "BUDGET_EXCEEDED",
            )
        if tracker.on_exceed == BUDGET_EXCEED_STOP:
            await self._safe(
                self._planning.abandon_plan(execution.execution_id, reason="BUDGET_EXCEEDED")
            )
            await self._checkpoint(instance.instance_id, execution.execution_id, "BUDGET_EXCEEDED")
            await self._safe(
                self._executions.transition(
                    execution.execution_id, EXECUTION_STOPPED, reason="BUDGET_EXCEEDED"
                )
            )
            await self._safe(self._lifecycle.stop(instance.instance_id, reason="BUDGET_EXCEEDED"))
            return LoopResult(
                instance.instance_id,
                execution.execution_id,
                _LOOP_STOPPED,
                iterations,
                "BUDGET_EXCEEDED",
            )
        return await self._fail(instance, execution, "BUDGET_EXCEEDED", iterations)

    async def _checkpoint(
        self,
        instance_id: str,
        execution_id: str,
        trigger: str,
        *,
        pending_action: dict | None = None,
    ) -> None:
        try:
            await self._checkpoints.create(
                instance_id=instance_id,
                execution_id=execution_id,
                trigger=trigger,
                pending_action=pending_action,
            )
        except AppError:
            # Checkpoint 失败不能掩盖主流程结果；恢复阶段会按 UNKNOWN 处理。
            pass

    async def _safe(self, action: Awaitable[object]) -> None:
        try:
            await action
        except AppError:
            pass

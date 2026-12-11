"""关闭步骤注册（E1-T01 / T03 / T10 / E13-B01）。

关闭顺序由注册顺序决定：停止认证清理 → 停止事件派发 → 停止受管后台任务
→ 关闭数据库 → 刷新日志。后台任务必须早于数据库释放，避免释放后继续写库。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import Enum

from bootstrap.service_registry import ServiceRegistry
from core.errors import AppError
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import (
    DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS,
    DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE,
    ShutdownTaskFailure,
)
from core.logging import flush_logging
from core.tasks import (
    BackgroundTaskManager,
    TaskState,
    seal_unmanaged_tasks,
    unmanaged_task_names,
    unseal_unmanaged_tasks,
)
from infrastructure.database.service import DatabaseService
from infrastructure.events.dispatcher import EventDispatcher
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.worker import AgentExecutionRunner
from modules.chat.retention import ChatRetentionTask
from modules.client.service import AuthCleanupTask

SHUTDOWN_STEP_TIMEOUT = 7.0
BACKGROUND_TASK_TIMEOUT = 3.0
# 两个内部停止操作共享的总预算，必须严格小于 Step timeout，留出协程退出余量。
BACKGROUND_TASK_BUDGET = BACKGROUND_TASK_TIMEOUT * 2


class DatabaseGateStatus(str, Enum):
    """Database Dispose 门控结论。"""

    CLEAR = "CLEAR"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class GateSourceResult:
    """单个任务来源的门控观测结果。"""

    source: str
    status: DatabaseGateStatus
    detail: str = ""


@dataclass(frozen=True)
class DatabaseGateVerdict:
    """一次快照门控的完整结论；UNKNOWN 优先级高于 BLOCKED。"""

    status: DatabaseGateStatus
    sources: tuple[GateSourceResult, ...] = ()

    @property
    def blocked_sources(self) -> tuple[GateSourceResult, ...]:
        return tuple(s for s in self.sources if s.status is not DatabaseGateStatus.CLEAR)

    @property
    def error_code(self) -> str | None:
        if self.status is DatabaseGateStatus.BLOCKED:
            return DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
        if self.status is DatabaseGateStatus.UNKNOWN:
            return DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE
        return None

    @property
    def message(self) -> str:
        """稳定的阻断原因摘要（不含异常原文），写入 ShutdownReport。"""

        if self.status is DatabaseGateStatus.CLEAR:
            return ""
        reason = (
            "仍有数据库访问任务存活"
            if self.status is DatabaseGateStatus.BLOCKED
            else "任务状态不可判定"
        )
        parts = [f"{item.source}: {item.detail}" for item in self.blocked_sources]
        return f"数据库关闭被阻断（{reason}）：" + "；".join(parts)


def evaluate_database_gate(services: ServiceRegistry) -> DatabaseGateVerdict:
    """同步快照所有数据库访问任务来源；调用方不得在检查与 Dispose 之间 await。

    不等待任务终止、不重试：任一来源无法可靠判定即为 UNKNOWN，默认阻断。
    """

    sources: list[GateSourceResult] = []
    _evaluate_managed_tasks(services, sources)
    _evaluate_runner(services, sources)
    _evaluate_run_registry(services, sources)
    _evaluate_task_state_source(
        services, sources, name="chat_retention_task", expected_type=ChatRetentionTask
    )
    _evaluate_task_state_source(
        services, sources, name="auth_cleanup", expected_type=AuthCleanupTask
    )
    _evaluate_task_state_source(
        services, sources, name="event_dispatcher", expected_type=EventDispatcher
    )
    _evaluate_unmanaged_tasks(sources)

    statuses = {source.status for source in sources}
    if DatabaseGateStatus.UNKNOWN in statuses:
        status = DatabaseGateStatus.UNKNOWN
    elif DatabaseGateStatus.BLOCKED in statuses:
        status = DatabaseGateStatus.BLOCKED
    else:
        status = DatabaseGateStatus.CLEAR
    return DatabaseGateVerdict(status=status, sources=tuple(sources))


def _evaluate_managed_tasks(services: ServiceRegistry, sources: list[GateSourceResult]) -> None:
    tasks = services.try_get("background_tasks")
    runner = services.try_get("agent_execution_runner")
    registry = services.try_get("agent_run_registry")
    if tasks is None:
        # 其余任务服务存在却缺少托管器：无法确认受管任务状态。
        if runner is not None or registry is not None:
            sources.append(
                GateSourceResult("background_tasks", DatabaseGateStatus.UNKNOWN, "任务管理器未登记")
            )
        return
    if not isinstance(tasks, BackgroundTaskManager):
        sources.append(
            GateSourceResult(
                "background_tasks", DatabaseGateStatus.UNKNOWN, "任务管理器类型不可识别"
            )
        )
        return
    try:
        if not tasks.closed:
            sources.append(
                GateSourceResult(
                    "background_tasks", DatabaseGateStatus.BLOCKED, "任务管理器尚未关闭"
                )
            )
            return
        names = tasks.active_task_names
    except Exception:  # noqa: BLE001 - 状态读取异常一律按未知处理
        sources.append(
            GateSourceResult("background_tasks", DatabaseGateStatus.UNKNOWN, "状态读取失败")
        )
        return
    if names:
        sources.append(
            GateSourceResult(
                "background_tasks",
                DatabaseGateStatus.BLOCKED,
                "活跃任务 " + ", ".join(names[:5]),
            )
        )
    else:
        sources.append(GateSourceResult("background_tasks", DatabaseGateStatus.CLEAR))


def _evaluate_runner(services: ServiceRegistry, sources: list[GateSourceResult]) -> None:
    runner = services.try_get("agent_execution_runner")
    if runner is None:
        return
    if not isinstance(runner, AgentExecutionRunner):
        sources.append(
            GateSourceResult(
                "agent_execution_runner", DatabaseGateStatus.UNKNOWN, "执行器类型不可识别"
            )
        )
        return
    try:
        active = runner.has_active_tasks
    except Exception:  # noqa: BLE001
        sources.append(
            GateSourceResult("agent_execution_runner", DatabaseGateStatus.UNKNOWN, "状态读取失败")
        )
        return
    sources.append(
        GateSourceResult(
            "agent_execution_runner",
            DatabaseGateStatus.BLOCKED if active else DatabaseGateStatus.CLEAR,
            "执行循环未终止" if active else "",
        )
    )


def _evaluate_run_registry(services: ServiceRegistry, sources: list[GateSourceResult]) -> None:
    registry = services.try_get("agent_run_registry")
    if registry is None:
        return
    if not isinstance(registry, AgentInstanceRunRegistry):
        sources.append(
            GateSourceResult("agent_run_registry", DatabaseGateStatus.UNKNOWN, "注册表类型不可识别")
        )
        return
    try:
        active = registry.active_instances
    except Exception:  # noqa: BLE001
        sources.append(
            GateSourceResult("agent_run_registry", DatabaseGateStatus.UNKNOWN, "状态读取失败")
        )
        return
    if active:
        # 认领只在执行任务 finally 中释放，仍有认领即代表任务尚未终止。
        sources.append(
            GateSourceResult(
                "agent_run_registry",
                DatabaseGateStatus.BLOCKED,
                "活跃实例 " + ", ".join(active[:5]),
            )
        )
    else:
        sources.append(GateSourceResult("agent_run_registry", DatabaseGateStatus.CLEAR))


def _evaluate_task_state_source(
    services: ServiceRegistry,
    sources: list[GateSourceResult],
    *,
    name: str,
    expected_type: type,
) -> None:
    service = services.try_get(name)
    if service is None:
        return
    if not isinstance(service, expected_type):
        sources.append(GateSourceResult(name, DatabaseGateStatus.UNKNOWN, "服务类型不可识别"))
        return
    try:
        state = service.task_state
    except Exception:  # noqa: BLE001
        sources.append(GateSourceResult(name, DatabaseGateStatus.UNKNOWN, "状态读取失败"))
        return
    if state is TaskState.RUNNING:
        sources.append(GateSourceResult(name, DatabaseGateStatus.BLOCKED, "任务仍存活"))
    elif state is TaskState.LOST:
        sources.append(GateSourceResult(name, DatabaseGateStatus.UNKNOWN, "任务引用丢失"))
    else:
        sources.append(GateSourceResult(name, DatabaseGateStatus.CLEAR))


def _evaluate_unmanaged_tasks(sources: list[GateSourceResult]) -> None:
    try:
        names = unmanaged_task_names()
    except Exception:  # noqa: BLE001
        sources.append(
            GateSourceResult("unmanaged_tasks", DatabaseGateStatus.UNKNOWN, "状态读取失败")
        )
        return
    if names:
        # 覆盖 SSE pump 与 Worker fallback 等未托管裸任务。
        sources.append(
            GateSourceResult(
                "unmanaged_tasks",
                DatabaseGateStatus.BLOCKED,
                "活跃任务 " + ", ".join(names[:5]),
            )
        )
    else:
        sources.append(GateSourceResult("unmanaged_tasks", DatabaseGateStatus.CLEAR))


def register_shutdown_steps(manager: LifecycleManager, *, services: ServiceRegistry) -> None:
    async def _stop_auth() -> None:
        cleanup = services.try_get("auth_cleanup")
        if isinstance(cleanup, AuthCleanupTask):
            await cleanup.stop()
        # Chat 清理与认证清理同为“启动后周期任务”，必须在数据库释放前终止。
        retention = services.try_get("chat_retention_task")
        if isinstance(retention, ChatRetentionTask):
            await retention.stop()

    async def _stop_events() -> None:
        dispatcher = services.try_get("event_dispatcher")
        if isinstance(dispatcher, EventDispatcher):
            await dispatcher.stop()

    async def _stop_background_tasks() -> None:
        """在统一 deadline 内依次停止 Runner 与受管后台任务。

        两个内部操作共享 ``BACKGROUND_TASK_BUDGET``（默认 6s），每个操作取
        ``min(单项上限 3s, 共享 deadline 剩余)``：两者不可能合计超过 6s，
        也不会各自独立获得满额预算。预算耗尽时以 0 秒预算执行，仅做取消与
        失败记录、不再等待。整体仍受 Step timeout 与全局 Shutdown 预算约束。
        """

        deadline = asyncio.get_running_loop().time() + BACKGROUND_TASK_BUDGET
        runner = services.try_get("agent_execution_runner")
        if isinstance(runner, AgentExecutionRunner):
            await runner.stop(timeout=_internal_budget(deadline))
        tasks = services.try_get("background_tasks")
        if isinstance(tasks, BackgroundTaskManager):
            await tasks.shutdown(timeout=_internal_budget(deadline))

    async def _dispose_database() -> None:
        service = services.try_get("database")
        if not isinstance(service, DatabaseService):
            return
        # 快照门控与 Dispose 之间不得 await，避免新的数据库访问任务插入。
        verdict = evaluate_database_gate(services)
        if verdict.status is not DatabaseGateStatus.CLEAR:
            raise AppError(
                verdict.message[:200],
                code=verdict.error_code,
                details={
                    "gate_status": verdict.status.value,
                    "blocked_sources": [item.source for item in verdict.blocked_sources],
                },
            )
        # 封锁裸任务创建入口：Dispose 期间 SSE pump / fallback 不得再启动。
        seal_unmanaged_tasks()
        try:
            await service.dispose()
        finally:
            unseal_unmanaged_tasks()

    manager.register_shutdown_step(
        "auth",
        _stop_auth,
        timeout=SHUTDOWN_STEP_TIMEOUT,
    )
    manager.register_shutdown_step(
        "events",
        _stop_events,
        timeout=SHUTDOWN_STEP_TIMEOUT,
    )
    manager.register_shutdown_step(
        "background_tasks",
        _stop_background_tasks,
        timeout=SHUTDOWN_STEP_TIMEOUT,
    )
    manager.register_shutdown_step(
        "database",
        _dispose_database,
        timeout=SHUTDOWN_STEP_TIMEOUT,
    )
    manager.register_shutdown_step("flush_logging", flush_logging, timeout=SHUTDOWN_STEP_TIMEOUT)
    manager.set_shutdown_task_collector(lambda: collect_background_task_failures(services))


def _remaining_seconds(deadline: float) -> float:
    """返回距离统一 deadline 的剩余秒数，永不为负。"""

    return max(0.0, deadline - asyncio.get_running_loop().time())


def _internal_budget(deadline: float) -> float:
    """单个内部操作的预算：取单项上限与共享 deadline 剩余时间的较小值。"""

    return min(BACKGROUND_TASK_TIMEOUT, _remaining_seconds(deadline))


def collect_background_task_failures(
    services: ServiceRegistry,
) -> tuple[ShutdownTaskFailure, ...]:
    """把任务停止阶段观测到的失败/超时转为安全的报告条目。"""

    failures: list[ShutdownTaskFailure] = []
    tasks = services.try_get("background_tasks")
    if isinstance(tasks, BackgroundTaskManager):
        for failure in tasks.failures:
            timed_out = failure.error_type == "TimeoutError"
            failures.append(
                ShutdownTaskFailure(
                    task_name=failure.name,
                    failure_type=failure.error_type,
                    error_code="TASK_TIMEOUT" if timed_out else "TASK_FAILED",
                    message="后台任务未在关闭期限内结束" if timed_out else "后台任务执行失败",
                    timed_out=timed_out,
                )
            )
    runner = services.try_get("agent_execution_runner")
    if isinstance(runner, AgentExecutionRunner):
        for name in runner.stop_timeouts:
            failures.append(
                ShutdownTaskFailure(
                    task_name=name,
                    failure_type="TimeoutError",
                    error_code="TASK_TIMEOUT",
                    message="执行循环未在关闭期限内结束",
                    timed_out=True,
                )
            )
    return tuple(failures)

"""E13-B03-03-3-02-A：BackgroundTaskManager 外部取消重试验证（单元）。

取消发生在真实 ``BackgroundTaskManager.shutdown()`` 内部的 ``asyncio.wait``
等待阶段（而非进入 shutdown 之前），验证：

- ``CancelledError`` 向调用方传播，不误入 STOPPED、不生成虚假 SUCCESS 报告；
- ``_closed`` 已为 True 时重试仍会重新取消并等待任务真正收敛；
- 活跃任务在重试前持续被 Database Gate 观测，Dispose 不被提前放行；
- 并发等待者在首个请求被取消后取到一致报告，且只 Dispose 一次。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from bootstrap import shutdown as shutdown_module
from bootstrap.service_registry import ServiceRegistry
from bootstrap.shutdown import (
    DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS,
    DatabaseGateStatus,
    evaluate_database_gate,
    register_shutdown_steps,
)
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import ShutdownOverallStatus, ShutdownStepStatus
from core.lifecycle.states import LifecycleState
from core.tasks import BackgroundTaskManager
from infrastructure.database.service import DatabaseService


class _TrackedWorker:
    """记录取消次数的受管任务；按配置忽略前 N 次取消以制造“取消后仍活跃”。"""

    def __init__(self, *, ignore_cancels: int) -> None:
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.cancel_count = 0
        self._ignore = ignore_cancels

    async def run(self) -> None:
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancel_count += 1
                self.cancelled.set()
                if self.cancel_count > self._ignore:
                    raise


class _RecordingDatabase(DatabaseService):
    """只记录 Dispose 次数的数据库替身；Gate 判定仍来自真实任务管理器。"""

    def __init__(self) -> None:
        self.dispose_calls = 0

    async def dispose(self) -> None:
        self.dispose_calls += 1


def _services(**entries: Any) -> ServiceRegistry:
    registry = ServiceRegistry()
    for name, service in entries.items():
        registry.register(name, service)
    return registry


def _step(report: Any, name: str) -> Any:
    return next(item for item in report.steps if item.name == name)


def _short_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 0.5)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.1)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.2)


async def _manager_for(services: ServiceRegistry) -> LifecycleManager:
    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=services)
    await manager.startup()
    return manager


async def _cancel_during_btm_shutdown(
    manager: LifecycleManager,
    worker: _TrackedWorker,
    tasks: BackgroundTaskManager,
) -> None:
    """在 BTM 已进入 asyncio.wait 等待阶段后取消 LifecycleManager.shutdown。"""

    request = asyncio.create_task(manager.shutdown())
    # worker 收到首次取消时，BTM 已取消任务并停在 asyncio.wait 上等待收敛。
    await asyncio.wait_for(worker.cancelled.wait(), timeout=2)
    assert tasks.closed is True
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request


async def _release(worker: _TrackedWorker, task: asyncio.Task[Any]) -> None:
    worker.release.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.02)


async def test_cancel_inside_btm_shutdown_propagates_without_false_success() -> None:
    worker = _TrackedWorker(ignore_cancels=1)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="managed-retention")
    await asyncio.sleep(0)
    manager = await _manager_for(_services(background_tasks=tasks))

    await _cancel_during_btm_shutdown(manager, worker, tasks)

    # 取消未被吞掉：任务仍存活，没有报告，状态保留 STOPPING 以便重试。
    assert managed.done() is False
    assert tasks.active_task_names == ("managed-retention",)
    assert tasks.failures == ()
    assert manager.last_shutdown_report is None
    assert manager.shutdown_cancelled is True
    assert manager.state is LifecycleState.STOPPING
    assert manager._shutdown_lock.locked() is False

    # 活跃任务仍能被 Gate 观测到，Dispose 不会被提前放行。
    verdict = evaluate_database_gate(_services(background_tasks=tasks))
    assert verdict.status is DatabaseGateStatus.BLOCKED
    blocked = next(item for item in verdict.sources if item.source == "background_tasks")
    assert "managed-retention" in blocked.detail

    await _release(worker, managed)
    assert tasks.active_count == 0


async def test_retry_after_cancel_reconverges_despite_closed_manager() -> None:
    worker = _TrackedWorker(ignore_cancels=1)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="managed-retention")
    await asyncio.sleep(0)
    database = _RecordingDatabase()
    manager = await _manager_for(_services(background_tasks=tasks, database=database))

    await _cancel_during_btm_shutdown(manager, worker, tasks)
    assert manager.last_shutdown_report is None

    report = await asyncio.wait_for(manager.shutdown(), timeout=5)

    # _closed=True 不等于关闭完成：重试再次取消并等待任务真正收敛。
    assert worker.cancel_count == 2
    assert managed.done() is True
    assert managed.cancelled() is True
    assert tasks.active_count == 0
    assert database.dispose_calls == 1
    assert report.succeeded is True
    assert report.cancellation_requested is True
    assert _step(report, "background_tasks").status is ShutdownStepStatus.SUCCESS
    assert _step(report, "database").status is ShutdownStepStatus.SUCCESS
    assert manager.state is LifecycleState.STOPPED
    assert manager.shutdown_cancelled is False
    assert manager.last_shutdown_report is report


async def test_retry_gate_blocks_dispose_while_task_stays_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _TrackedWorker(ignore_cancels=10_000)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="managed-retention")
    await asyncio.sleep(0)
    database = _RecordingDatabase()
    manager = await _manager_for(_services(background_tasks=tasks, database=database))

    await _cancel_during_btm_shutdown(manager, worker, tasks)

    # 重试阶段使用短预算，让 BTM 快速记录超时后继续关闭流程。
    _short_budgets(monkeypatch)
    report = await asyncio.wait_for(manager.shutdown(), timeout=5)

    assert tasks.closed is True
    assert tasks.active_task_names == ("managed-retention",)
    assert database.dispose_calls == 0
    database_step = _step(report, "database")
    assert database_step.status is ShutdownStepStatus.FAILED
    assert database_step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
    assert report.cancellation_requested is True
    assert report.timed_out_task_count == 1
    assert report.task_failures[0].task_name == "managed-retention"
    assert manager.state is LifecycleState.STOPPED
    # 冻结的报告如实反映阻断结果，重试不会把它改写成 SUCCESS。
    assert await manager.shutdown() is report

    # 任务真正结束后允许再次重试：BTM 收敛、Gate 转为 CLEAR。
    await _release(worker, managed)
    assert tasks.active_count == 0
    assert evaluate_database_gate(_services(background_tasks=tasks)).status is (
        DatabaseGateStatus.CLEAR
    )
    await asyncio.wait_for(tasks.shutdown(), timeout=1)


async def test_concurrent_waiter_completes_after_cancel_inside_btm() -> None:
    worker = _TrackedWorker(ignore_cancels=1)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="managed-retention")
    await asyncio.sleep(0)
    database = _RecordingDatabase()
    manager = await _manager_for(_services(background_tasks=tasks, database=database))

    first = asyncio.create_task(manager.shutdown())
    await asyncio.wait_for(worker.cancelled.wait(), timeout=2)
    second = asyncio.create_task(manager.shutdown())
    third = asyncio.create_task(manager.shutdown())
    await asyncio.sleep(0.01)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    reports = await asyncio.wait_for(asyncio.gather(second, third), timeout=5)

    # 等待者被唤醒并重试：同一报告、只 Dispose 一次、不停留在 STOPPING。
    assert reports[0] is reports[1]
    assert reports[0].succeeded is True
    assert reports[0].cancellation_requested is True
    assert database.dispose_calls == 1
    assert worker.cancel_count == 2
    assert managed.cancelled() is True
    assert manager.state is LifecycleState.STOPPED
    assert manager.last_shutdown_report is reports[0]
    assert manager._shutdown_lock.locked() is False

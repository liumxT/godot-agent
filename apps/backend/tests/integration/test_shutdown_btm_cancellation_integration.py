"""E13-B03-03-3-02-A：BackgroundTaskManager 外部取消重试验证（集成）。

使用真实 LifecycleManager + 真实 BackgroundTaskManager + 真实 SQLite
DatabaseService（含真实 Dispose 路径），验证取消发生在
``BackgroundTaskManager.shutdown()`` 内部等待阶段时的：

- ``CancelledError`` 传播与状态不误入 STOPPED；
- ``last_shutdown_report`` 不误报 SUCCESS；
- 活跃任务被 Database Gate 持续观测，Dispose 不早于 Gate 放行；
- ``_closed`` 已置位时重试仍执行必要的取消与收敛；
- 并发等待者的锁释放、唤醒与单次 Dispose。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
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
from config.settings import Settings, load_settings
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


class _CountingDatabase(DatabaseService):
    """真实 SQLite 生命周期路径上统计 Dispose 次数，验证不会重复释放。"""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.dispose_calls = 0

    async def dispose(self) -> None:
        self.dispose_calls += 1
        await super().dispose()


def _settings(tmp_path: Path) -> Settings:
    database = tmp_path / "data" / "btm-cancel.db"
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        environment="test",
    )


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


async def _cancel_during_btm_shutdown(
    manager: LifecycleManager,
    worker: _TrackedWorker,
    tasks: BackgroundTaskManager,
) -> None:
    """在 BTM 已进入 asyncio.wait 等待阶段后取消 LifecycleManager.shutdown。"""

    request = asyncio.create_task(manager.shutdown())
    # worker 收到首次取消时，BTM 已取消任务并停在 asyncio.wait 上等待收敛。
    await asyncio.wait_for(worker.cancelled.wait(), timeout=5)
    assert tasks.closed is True
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request


async def _release(worker: _TrackedWorker, task: asyncio.Task[Any]) -> None:
    worker.release.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.02)


async def test_cancel_inside_btm_shutdown_then_retry_disposes_once(tmp_path: Path) -> None:
    database = _CountingDatabase(_settings(tmp_path))
    await database.initialize()
    worker = _TrackedWorker(ignore_cancels=1)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="chat-retention-loop")
    await asyncio.sleep(0)
    services = _services(background_tasks=tasks, database=database)
    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=services)
    await manager.startup()

    try:
        await _cancel_during_btm_shutdown(manager, worker, tasks)

        assert managed.done() is False
        assert manager.last_shutdown_report is None
        assert manager.shutdown_cancelled is True
        assert manager.state is LifecycleState.STOPPING
        assert database.dispose_calls == 0
        assert database.is_initialized is True
        verdict = evaluate_database_gate(services)
        assert verdict.status is DatabaseGateStatus.BLOCKED
        assert any("chat-retention-loop" in item.detail for item in verdict.blocked_sources)

        report = await asyncio.wait_for(manager.shutdown(), timeout=10)

        # BTM 已 closed 不代表关闭完成：重试再次取消并等待任务收敛后才放行 Dispose。
        assert worker.cancel_count == 2
        assert managed.cancelled() is True
        assert tasks.active_count == 0
        assert database.dispose_calls == 1
        assert database.is_initialized is False
        assert report.succeeded is True
        assert report.cancellation_requested is True
        assert _step(report, "background_tasks").status is ShutdownStepStatus.SUCCESS
        assert _step(report, "database").status is ShutdownStepStatus.SUCCESS
        assert manager.state is LifecycleState.STOPPED
        assert manager.shutdown_cancelled is False
    finally:
        worker.release.set()
        await asyncio.gather(managed, return_exceptions=True)
        if database.is_initialized:
            await database.dispose()


async def test_retry_with_live_task_blocks_dispose_until_task_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = _CountingDatabase(_settings(tmp_path))
    await database.initialize()
    worker = _TrackedWorker(ignore_cancels=10_000)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="chat-retention-loop")
    await asyncio.sleep(0)
    services = _services(background_tasks=tasks, database=database)
    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=services)
    await manager.startup()

    try:
        await _cancel_during_btm_shutdown(manager, worker, tasks)

        # 重试阶段使用短预算，让 BTM 快速记录超时后继续关闭流程。
        _short_budgets(monkeypatch)
        report = await asyncio.wait_for(manager.shutdown(), timeout=10)

        assert tasks.closed is True
        assert tasks.active_task_names == ("chat-retention-loop",)
        assert database.dispose_calls == 0
        assert database.is_initialized is True
        assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
        assert report.cancellation_requested is True
        assert report.timed_out_task_count == 1
        assert report.task_failures[0].task_name == "chat-retention-loop"
        database_step = _step(report, "database")
        assert database_step.status is ShutdownStepStatus.FAILED
        assert database_step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
        assert manager.state is LifecycleState.STOPPED
        # 冻结的报告如实反映阻断，不退化为 SUCCESS。
        assert await manager.shutdown() is report

        # 任务真正结束后允许再次重试：BTM 收敛、Gate 放行、Dispose 成功。
        await _release(worker, managed)
        assert tasks.active_count == 0
        assert evaluate_database_gate(services).status is DatabaseGateStatus.CLEAR
        await asyncio.wait_for(tasks.shutdown(), timeout=1)
        await database.dispose()
        assert database.dispose_calls == 1
        assert database.is_initialized is False
    finally:
        worker.release.set()
        await asyncio.gather(managed, return_exceptions=True)
        if database.is_initialized:
            await database.dispose()


async def test_concurrent_waiter_retries_after_cancel_inside_btm(tmp_path: Path) -> None:
    database = _CountingDatabase(_settings(tmp_path))
    await database.initialize()
    worker = _TrackedWorker(ignore_cancels=1)
    tasks = BackgroundTaskManager(shutdown_timeout=5)
    managed = tasks.create(worker.run(), name="chat-retention-loop")
    await asyncio.sleep(0)
    services = _services(background_tasks=tasks, database=database)
    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=services)
    await manager.startup()

    try:
        first = asyncio.create_task(manager.shutdown())
        await asyncio.wait_for(worker.cancelled.wait(), timeout=5)
        second = asyncio.create_task(manager.shutdown())
        third = asyncio.create_task(manager.shutdown())
        await asyncio.sleep(0.01)

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        reports = await asyncio.wait_for(asyncio.gather(second, third), timeout=10)

        # 等待者被唤醒并重试：同一报告、只 Dispose 一次、不停留在 STOPPING。
        assert reports[0] is reports[1]
        assert reports[0].succeeded is True
        assert reports[0].cancellation_requested is True
        assert database.dispose_calls == 1
        assert database.is_initialized is False
        assert worker.cancel_count == 2
        assert managed.cancelled() is True
        assert manager.state is LifecycleState.STOPPED
        assert manager.last_shutdown_report is reports[0]
        assert manager._shutdown_lock.locked() is False
    finally:
        worker.release.set()
        await asyncio.gather(managed, return_exceptions=True)
        if database.is_initialized:
            await database.dispose()

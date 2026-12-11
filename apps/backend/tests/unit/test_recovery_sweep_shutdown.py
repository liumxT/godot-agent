"""E13-B04：恢复扫描与关闭并发（单元）。

补齐 B-04「关闭与并发热路径测试」中缺失的场景：

- ``agent-recovery-sweep`` 正在执行时触发关闭，任务必须被取消并收敛；
- 恢复扫描忽略取消时，必须记录超时并由 Database Gate 阻止 Dispose。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from bootstrap import shutdown as shutdown_module
from bootstrap.service_registry import ServiceRegistry
from bootstrap.shutdown import (
    DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS,
    register_shutdown_steps,
)
from bootstrap.startup import start_agent_recovery_sweep
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import ShutdownOverallStatus, ShutdownStepStatus
from core.tasks import BackgroundTaskManager
from infrastructure.database.service import DatabaseService
from modules.agent_runtime.recovery import RecoveryCoordinator


class _BlockingRecovery(RecoveryCoordinator):
    """模拟仍在执行中的恢复扫描；取消时记录并向上传播。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.cancelled = 0

    async def recover_all(self, *, limit: int = 200) -> list[Any]:
        self.entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return []


class _StubbornRecovery(RecoveryCoordinator):
    """忽略取消的恢复扫描，用于验证超时记录与 Gate 阻断。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def recover_all(self, *, limit: int = 200) -> list[Any]:
        self.entered.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                continue
        return []


class _RecordingDatabase(DatabaseService):
    """只记录 Dispose 次数的数据库替身。"""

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


async def test_shutdown_cancels_inflight_recovery_sweep() -> None:
    tasks = BackgroundTaskManager()
    coordinator = _BlockingRecovery()
    services = _services(agent_recovery_coordinator=coordinator)
    sweep = start_agent_recovery_sweep(
        task_manager=tasks,
        services=services,
        logger=logging.getLogger("test.recovery"),
    )
    assert sweep is not None
    await asyncio.wait_for(coordinator.entered.wait(), timeout=1)
    assert tasks.active_task_names == ("agent-recovery-sweep",)

    manager = LifecycleManager(shutdown_timeout=5)
    manager.register_shutdown_step("background_tasks", tasks.shutdown, timeout=5)
    await manager.startup()
    report = await asyncio.wait_for(manager.shutdown(), timeout=5)

    assert sweep.cancelled() is True
    assert coordinator.cancelled == 1
    assert tasks.closed is True
    assert tasks.active_count == 0
    assert report.succeeded is True
    assert _step(report, "background_tasks").status is ShutdownStepStatus.SUCCESS


async def test_recovery_sweep_ignoring_cancel_blocks_database_dispose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tasks = BackgroundTaskManager()
    coordinator = _StubbornRecovery()
    database = _RecordingDatabase()
    services = _services(background_tasks=tasks, database=database)
    services.register("agent_recovery_coordinator", coordinator)
    sweep = start_agent_recovery_sweep(
        task_manager=tasks,
        services=services,
        logger=logging.getLogger("test.recovery"),
    )
    assert sweep is not None
    await asyncio.wait_for(coordinator.entered.wait(), timeout=1)

    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 0.5)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.05)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.1)
    manager = LifecycleManager(shutdown_timeout=5)
    register_shutdown_steps(manager, services=services)
    await manager.startup()
    report = await asyncio.wait_for(manager.shutdown(), timeout=5)

    # 恢复扫描仍存活：超时被记录，Gate 阻断 Dispose，报告不得为 SUCCESS。
    assert tasks.closed is True
    assert "agent-recovery-sweep" in tasks.active_task_names
    assert database.dispose_calls == 0
    database_step = _step(report, "database")
    assert database_step.status is ShutdownStepStatus.FAILED
    assert database_step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
    assert report.timed_out_task_count == 1
    assert report.task_failures[0].task_name == "agent-recovery-sweep"

    # 扫描真正结束后允许再次重试并收敛。
    coordinator.release.set()
    await asyncio.gather(sweep, return_exceptions=True)
    await asyncio.sleep(0.02)
    assert tasks.active_count == 0

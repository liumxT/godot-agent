"""E13-B01 后台任务托管测试。

覆盖：任务注册/完成追踪、异常观测、取消与超时、关闭后拒绝创建、
Recovery Sweep 托管、Worker 停止清理执行循环、关闭顺序早于数据库释放。
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from bootstrap.service_registry import ServiceRegistry
from bootstrap.startup import start_agent_recovery_sweep
from core.lifecycle.manager import LifecycleManager
from core.tasks import BackgroundTaskManager
from modules.agent_runtime.recovery import RecoveryCoordinator
from modules.agent_runtime.worker import AgentExecutionRunner


async def test_task_is_registered_and_tracked_until_completion() -> None:
    manager = BackgroundTaskManager()
    gate = asyncio.Event()

    async def wait() -> None:
        await gate.wait()

    task = manager.create(wait(), name="wait-task")
    assert task.get_name() == "wait-task"
    assert manager.active_count == 1

    gate.set()
    await task
    await asyncio.sleep(0)
    assert manager.active_count == 0
    assert manager.failures == ()


async def test_task_failure_is_observed() -> None:
    manager = BackgroundTaskManager()

    async def boom() -> None:
        raise ValueError("boom")

    task = manager.create(boom(), name="boom-task")
    assert task.get_name() == "boom-task"
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)

    assert manager.active_count == 0
    assert len(manager.failures) == 1
    failure = manager.failures[0]
    assert (failure.name, failure.error_type) == ("boom-task", "ValueError")
    assert "boom" in failure.message


async def test_shutdown_cancels_pending_tasks() -> None:
    manager = BackgroundTaskManager()

    async def forever() -> None:
        await asyncio.sleep(3600)

    task = manager.create(forever(), name="forever")
    await asyncio.sleep(0)
    await manager.shutdown(timeout=1.0)

    assert task.cancelled()
    assert manager.active_count == 0
    assert manager.closed is True


async def test_shutdown_is_bounded_for_task_ignoring_cancel() -> None:
    manager = BackgroundTaskManager()
    started = asyncio.Event()
    release = asyncio.Event()

    async def stubborn() -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await release.wait()

    task = manager.create(stubborn(), name="stubborn")
    await started.wait()

    await asyncio.wait_for(manager.shutdown(timeout=0.05), timeout=1.0)
    assert any(failure.error_type == "TimeoutError" for failure in manager.failures)

    release.set()
    await asyncio.gather(task, return_exceptions=True)


async def test_create_after_shutdown_is_rejected() -> None:
    manager = BackgroundTaskManager()
    await manager.shutdown()

    async def noop() -> None:
        return None

    with pytest.raises(RuntimeError):
        manager.create(noop(), name="late-task")


class _SweepCoordinator(RecoveryCoordinator):
    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate
        self.calls = 0

    async def recover_all(self):
        self.calls += 1
        await self._gate.wait()
        return []


async def test_recovery_sweep_is_managed() -> None:
    manager = BackgroundTaskManager()
    services = ServiceRegistry()
    gate = asyncio.Event()
    coordinator = _SweepCoordinator(gate)
    services.register("agent_recovery_coordinator", coordinator)

    task = start_agent_recovery_sweep(
        task_manager=manager,
        services=services,
        logger=logging.getLogger("test.recovery"),
    )

    assert task is not None
    assert task.get_name() == "agent-recovery-sweep"
    assert manager.active_count == 1
    await asyncio.sleep(0)
    assert coordinator.calls == 1

    gate.set()
    await task
    await asyncio.sleep(0)
    assert manager.active_count == 0


class _StubLoop:
    def __init__(self) -> None:
        self.runs: list[str] = []

    async def run(self, instance_id: str):
        self.runs.append(instance_id)
        await asyncio.sleep(3600)


class _StubScheduler:
    def __init__(self, instance_id: str) -> None:
        self._instance_id = instance_id
        self._claimed = False

    async def claim_next(self):
        if self._claimed:
            return None
        self._claimed = True
        return SimpleNamespace(instance_id=self._instance_id)


async def test_worker_stop_cancels_execution_loops() -> None:
    manager = BackgroundTaskManager()
    loop = _StubLoop()
    runner = AgentExecutionRunner(
        loop_provider=lambda: loop,
        scheduler=_StubScheduler("ins_1"),
        poll_interval=0.01,
        task_manager=manager,
    )

    runner.start()
    assert manager.active_count == 1
    for _ in range(100):
        if loop.runs:
            break
        await asyncio.sleep(0.01)
    assert loop.runs == ["ins_1"]
    assert manager.active_count == 2

    await runner.stop(timeout=1.0)
    await asyncio.sleep(0)
    assert manager.active_count == 0


async def test_shutdown_stops_tasks_before_database_dispose() -> None:
    manager = BackgroundTaskManager()
    writes = 0
    writes_at_dispose: int | None = None

    async def writer() -> None:
        nonlocal writes
        while True:
            writes += 1
            await asyncio.sleep(0.001)

    manager.create(writer(), name="db-writer")
    lifecycle = LifecycleManager()

    async def stop_tasks() -> None:
        await manager.shutdown(timeout=1.0)

    async def dispose_database() -> None:
        nonlocal writes_at_dispose
        writes_at_dispose = writes

    lifecycle.register_shutdown_step("background_tasks", stop_tasks)
    lifecycle.register_shutdown_step("database", dispose_database)

    await lifecycle.startup()
    await asyncio.sleep(0.02)
    await lifecycle.shutdown()

    assert writes_at_dispose is not None
    await asyncio.sleep(0.02)
    assert writes == writes_at_dispose
    assert manager.active_count == 0

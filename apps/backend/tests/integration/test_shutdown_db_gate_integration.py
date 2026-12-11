"""E13-B03-03-2：Database Dispose 门控集成测试。

使用真实 LifecycleManager + 真实 Shutdown 步骤编排 + 真实 SQLite DatabaseService，
验证门控阻断、放行、并发与竞态语义。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from bootstrap import shutdown as shutdown_module
from bootstrap.service_registry import ServiceRegistry
from bootstrap.shutdown import register_shutdown_steps
from config.settings import Settings, load_settings
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import (
    DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS,
    DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE,
    ShutdownOverallStatus,
    ShutdownStepStatus,
)
from core.tasks import BackgroundTaskManager, spawn_unmanaged_task
from infrastructure.database.service import DatabaseService
from infrastructure.events.dispatcher import EventDispatcher
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.worker import AgentExecutionRunner
from modules.chat.retention import ChatRetentionTask
from modules.client.service import AuthCleanupTask


async def _noop() -> None:
    return None


async def _stubborn(release: asyncio.Event) -> None:
    """忽略取消，直到显式释放。"""

    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue


async def _finish(release: asyncio.Event, *tasks: asyncio.Task[Any]) -> None:
    release.set()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.sleep(0.02)


class _StubService:
    async def purge_expired(self) -> int:
        return 0


class _StuckRetention(ChatRetentionTask):
    """模拟 stop 未能在期限内终止任务的 Chat 清理任务。"""

    async def stop(self) -> None:
        return None


class _StuckAuthCleanup(AuthCleanupTask):
    """模拟 stop 未能在期限内终止任务的认证清理任务。"""

    async def stop(self) -> None:
        return None


class _StuckDispatcher(EventDispatcher):
    """模拟 stop 未能在期限内终止任务的事件派发器。"""

    async def stop(self) -> None:
        return None


class _CountingDatabase(DatabaseService):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.dispose_calls = 0

    async def dispose(self) -> None:
        self.dispose_calls += 1
        await super().dispose()


class _BlockingDatabase(DatabaseService):
    """Dispose 进入临界区后暂停，供验证门控与 Dispose 之间的竞态。"""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.dispose_started = asyncio.Event()
        self.proceed = asyncio.Event()

    async def dispose(self) -> None:
        self.dispose_started.set()
        await self.proceed.wait()
        await super().dispose()


class _ReleasingTasks(BackgroundTaskManager):
    """停止前先释放任务，模拟任务在门控检查前完成。"""

    def __init__(self, release: asyncio.Event) -> None:
        super().__init__()
        self._release = release

    async def shutdown(self, *, timeout: float | None = None) -> None:
        self._release.set()
        await asyncio.sleep(0.02)
        await super().shutdown(timeout=timeout)


def _settings(tmp_path: Path) -> Settings:
    database = tmp_path / "data" / "gate.db"
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        environment="test",
    )


@pytest.fixture()
async def database(tmp_path: Path) -> AsyncIterator[DatabaseService]:
    service = DatabaseService(_settings(tmp_path))
    await service.initialize()
    yield service
    await service.dispose()


def _services(**entries: Any) -> ServiceRegistry:
    registry = ServiceRegistry()
    for name, service in entries.items():
        registry.register(name, service)
    return registry


async def _shutdown(services: ServiceRegistry, *, timeout: float = 10.0) -> Any:
    manager = LifecycleManager(shutdown_timeout=timeout)
    register_shutdown_steps(manager, services=services)
    await manager.startup()
    return await manager.shutdown()


def _step(report: Any, name: str) -> Any:
    return next(item for item in report.steps if item.name == name)


def _short_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 0.5)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.1)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.2)


async def test_clear_gate_disposes_real_database(database: DatabaseService) -> None:
    report = await _shutdown(_services(database=database))

    assert database.is_initialized is False
    assert _step(report, "database").status is ShutdownStepStatus.SUCCESS
    assert report.overall_status is ShutdownOverallStatus.SUCCESS


async def test_managed_active_task_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    task = tasks.create(_stubborn(release), name="chat-agent-loop:session-1")
    await asyncio.sleep(0)

    report = await _shutdown(_services(database=database, background_tasks=tasks))
    await _finish(release, task)

    step = _step(report, "database")
    assert step.status is ShutdownStepStatus.FAILED
    assert step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert step.message is not None and "数据库关闭被阻断" in step.message
    # 该受管任务同样代表 Chat Stream 的 loop_task。
    assert "chat-agent-loop:session-1" in step.message
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_runner_active_task_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    runner = AgentExecutionRunner(loop_provider=cast(Any, lambda: None), scheduler=cast(Any, None))
    child = asyncio.create_task(_stubborn(release), name="agent-loop:instance-1")
    runner._children.add(child)
    await asyncio.sleep(0)

    report = await _shutdown(
        _services(database=database, background_tasks=tasks, agent_execution_runner=runner)
    )
    await _finish(release, child)

    assert _step(report, "database").error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_registry_claim_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("instance-1")

    report = await _shutdown(
        _services(database=database, background_tasks=tasks, agent_run_registry=registry)
    )
    registry.release("instance-1", token)

    assert _step(report, "database").error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_chat_retention_active_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    retention = _StuckRetention(cast(Any, _StubService()), interval_seconds=3600)
    await retention.start()
    await asyncio.sleep(0.02)

    report = await _shutdown(_services(database=database, chat_retention_task=retention))
    await ChatRetentionTask.stop(retention)

    step = _step(report, "database")
    assert step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert step.message is not None and "chat_retention_task" in step.message
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_auth_cleanup_active_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    cleanup = _StuckAuthCleanup(cast(Any, _StubService()), interval_seconds=3600)
    await cleanup.start()

    report = await _shutdown(_services(database=database, auth_cleanup=cleanup))
    await AuthCleanupTask.stop(cleanup)

    assert _step(report, "database").error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_event_dispatcher_active_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    release = asyncio.Event()
    dispatcher = _StuckDispatcher(cast(Any, None), cast(Any, None))
    dispatcher._task = asyncio.create_task(_stubborn(release), name="event-dispatcher")
    dispatcher._started = True
    await asyncio.sleep(0)

    report = await _shutdown(_services(database=database, event_dispatcher=dispatcher))
    await _finish(release, cast(asyncio.Task[Any], dispatcher._task))

    assert _step(report, "database").error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_sse_pump_active_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    release = asyncio.Event()
    pump = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)

    report = await _shutdown(_services(database=database))
    await _finish(release, pump)

    step = _step(report, "database")
    assert step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert step.message is not None and "sse-pump" in step.message
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_cancel_requested_but_alive_blocks_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    task = tasks.create(_stubborn(release), name="cancelled-not-terminated")
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert task.done() is False

    report = await _shutdown(_services(database=database, background_tasks=tasks))
    await _finish(release, task)

    assert _step(report, "database").error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_unknown_gate_does_not_dispose(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)

    report = await _shutdown(_services(database=database, event_dispatcher=object()))

    step = _step(report, "database")
    assert step.error_code == DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE
    assert step.message is not None and "任务状态不可判定" in step.message
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_gate_respects_shutdown_timeout(
    database: DatabaseService, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_budgets(monkeypatch)
    release = asyncio.Event()
    pump = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)

    loop = asyncio.get_running_loop()
    started = loop.time()
    report = await _shutdown(_services(database=database), timeout=0.3)
    elapsed = loop.time() - started
    await _finish(release, pump)

    assert elapsed < 1.0
    assert database.is_initialized is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_concurrent_shutdown_disposes_once(tmp_path: Path) -> None:
    database = _CountingDatabase(_settings(tmp_path))
    await database.initialize()
    manager = LifecycleManager(shutdown_timeout=10.0)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    first, second = await asyncio.gather(manager.shutdown(), manager.shutdown())

    assert first is second
    assert database.dispose_calls == 1
    assert database.is_initialized is False
    assert first.overall_status is ShutdownOverallStatus.SUCCESS


async def test_concurrent_shutdown_does_not_release_blocked_dispose(
    tmp_path: Path,
) -> None:
    database = _CountingDatabase(_settings(tmp_path))
    await database.initialize()
    release = asyncio.Event()
    pump = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)
    manager = LifecycleManager(shutdown_timeout=2.0)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    first, second = await asyncio.gather(manager.shutdown(), manager.shutdown())
    await _finish(release, pump)

    assert first is second
    assert database.dispose_calls == 0
    assert database.is_initialized is True
    assert first.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_no_new_unmanaged_task_between_gate_and_dispose(
    tmp_path: Path,
) -> None:
    database = _BlockingDatabase(_settings(tmp_path))
    await database.initialize()
    manager = LifecycleManager(shutdown_timeout=5.0)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    shutdown_task = asyncio.create_task(manager.shutdown())
    await asyncio.wait_for(database.dispose_started.wait(), timeout=2.0)
    with pytest.raises(RuntimeError):
        spawn_unmanaged_task(_noop(), name="late-task")
    database.proceed.set()
    report = await shutdown_task

    assert database.is_initialized is False
    assert report.overall_status is ShutdownOverallStatus.SUCCESS


async def test_task_finished_before_gate_is_clear(tmp_path: Path) -> None:
    database = _CountingDatabase(_settings(tmp_path))
    await database.initialize()
    release = asyncio.Event()
    tasks = _ReleasingTasks(release)
    task = tasks.create(_stubborn(release), name="finishing-task")
    await asyncio.sleep(0)

    report = await _shutdown(_services(database=database, background_tasks=tasks))
    await _finish(release, task)

    assert task.done() is True
    assert database.dispose_calls == 1
    assert database.is_initialized is False
    assert report.overall_status is ShutdownOverallStatus.SUCCESS

"""E13-B03-03-2：Database Dispose 活跃任务门控单元测试。

覆盖 CLEAR / BLOCKED / UNKNOWN 三态、各任务来源、取消未终止、引用丢失、
状态读取失败、错误码与 Shutdown Overall Status 映射。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest

from app.api.chat import _with_heartbeat
from bootstrap.service_registry import ServiceRegistry
from bootstrap.shutdown import (
    DatabaseGateStatus,
    evaluate_database_gate,
    register_shutdown_steps,
)
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import (
    DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS,
    DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE,
    ShutdownOverallStatus,
    ShutdownStepStatus,
)
from core.tasks import (
    BackgroundTaskManager,
    TaskState,
    seal_unmanaged_tasks,
    spawn_unmanaged_task,
    unmanaged_task_names,
    unseal_unmanaged_tasks,
)
from infrastructure.database.service import DatabaseService
from infrastructure.events.dispatcher import EventDispatcher
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.worker import AgentExecutionRunner
from modules.chat.retention import ChatRetentionTask
from modules.chat.streaming import ChatStreamEvent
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


def _services(**entries: Any) -> ServiceRegistry:
    registry = ServiceRegistry()
    for name, service in entries.items():
        registry.register(name, service)
    return registry


def _runner() -> AgentExecutionRunner:
    return AgentExecutionRunner(loop_provider=cast(Any, lambda: None), scheduler=cast(Any, None))


def _retention() -> ChatRetentionTask:
    return ChatRetentionTask(cast(Any, None))


def _auth_cleanup() -> AuthCleanupTask:
    return AuthCleanupTask(cast(Any, None))


def _dispatcher() -> EventDispatcher:
    return EventDispatcher(cast(Any, None), cast(Any, None))


class _StubService:
    async def purge_expired(self) -> int:
        return 0


class _BrokenTasks(BackgroundTaskManager):
    @property
    def active_task_names(self) -> tuple[str, ...]:
        raise RuntimeError("state unavailable")


class _BrokenRunner(AgentExecutionRunner):
    @property
    def has_active_tasks(self) -> bool:
        raise RuntimeError("state unavailable")


class _BrokenRegistry(AgentInstanceRunRegistry):
    @property
    def active_instances(self) -> tuple[str, ...]:
        raise RuntimeError("state unavailable")


class _BrokenRetention(ChatRetentionTask):
    @property
    def task_state(self) -> TaskState:
        raise RuntimeError("state unavailable")


class _FakeDatabase(DatabaseService):
    def __init__(self, *, fail: bool = False) -> None:
        self.disposed = 0
        self.fail = fail

    async def dispose(self) -> None:
        self.disposed += 1
        if self.fail:
            raise RuntimeError("dispose failed")


async def _shutdown(services: ServiceRegistry, *, timeout: float = 10.0) -> Any:
    manager = LifecycleManager(shutdown_timeout=timeout)
    register_shutdown_steps(manager, services=services)
    await manager.startup()
    return await manager.shutdown()


def _source(verdict: Any, name: str) -> Any:
    return next(item for item in verdict.sources if item.source == name)


# ---------------------------------------------------------------------------
# Gate 三态与任务来源
# ---------------------------------------------------------------------------


async def test_gate_clear_without_registered_tasks() -> None:
    verdict = evaluate_database_gate(_services())

    assert verdict.status is DatabaseGateStatus.CLEAR
    assert verdict.error_code is None
    assert verdict.message == ""
    assert _source(verdict, "unmanaged_tasks").status is DatabaseGateStatus.CLEAR


async def test_gate_clear_when_all_sources_idle() -> None:
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    services = _services(
        background_tasks=tasks,
        agent_execution_runner=_runner(),
        agent_run_registry=AgentInstanceRunRegistry(),
        chat_retention_task=_retention(),
        auth_cleanup=_auth_cleanup(),
        event_dispatcher=_dispatcher(),
    )

    verdict = evaluate_database_gate(services)

    assert verdict.status is DatabaseGateStatus.CLEAR
    for name in (
        "background_tasks",
        "agent_execution_runner",
        "agent_run_registry",
        "chat_retention_task",
        "auth_cleanup",
        "event_dispatcher",
    ):
        assert _source(verdict, name).status is DatabaseGateStatus.CLEAR


async def test_gate_blocked_by_active_managed_task() -> None:
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    task = tasks.create(_stubborn(release), name="retained-task")
    await asyncio.sleep(0)
    await tasks.shutdown(timeout=0)

    verdict = evaluate_database_gate(_services(background_tasks=tasks))
    await _finish(release, task)

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert verdict.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert "retained-task" in verdict.message


async def test_gate_blocked_when_manager_not_closed() -> None:
    verdict = evaluate_database_gate(_services(background_tasks=BackgroundTaskManager()))

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert _source(verdict, "background_tasks").detail == "任务管理器尚未关闭"


async def test_cancel_requested_but_alive_is_blocked() -> None:
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    task = tasks.create(_stubborn(release), name="cancelled-but-alive")
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    await tasks.shutdown(timeout=0)
    assert task.done() is False

    verdict = evaluate_database_gate(_services(background_tasks=tasks))
    await _finish(release, task)

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert "cancelled-but-alive" in verdict.message


async def test_gate_blocked_by_runner_active_task() -> None:
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    runner = _runner()
    child = asyncio.create_task(_stubborn(release), name="agent-loop:1")
    runner._children.add(child)
    await asyncio.sleep(0)

    verdict = evaluate_database_gate(
        _services(background_tasks=tasks, agent_execution_runner=runner)
    )
    await _finish(release, child)

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert _source(verdict, "agent_execution_runner").detail == "执行循环未终止"


async def test_gate_blocked_by_registry_claim() -> None:
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("instance-1")

    verdict = evaluate_database_gate(_services(background_tasks=tasks, agent_run_registry=registry))
    registry.release("instance-1", token)

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert "instance-1" in verdict.message


async def test_gate_blocked_by_chat_retention_running() -> None:
    retention = ChatRetentionTask(cast(Any, _StubService()), interval_seconds=3600)
    await retention.start()

    verdict = evaluate_database_gate(_services(chat_retention_task=retention))
    await retention.stop()

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert _source(verdict, "chat_retention_task").detail == "任务仍存活"


async def test_gate_blocked_by_auth_cleanup_running() -> None:
    cleanup = AuthCleanupTask(cast(Any, _StubService()), interval_seconds=3600)
    await cleanup.start()

    verdict = evaluate_database_gate(_services(auth_cleanup=cleanup))
    await cleanup.stop()

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert _source(verdict, "auth_cleanup").detail == "任务仍存活"


async def test_gate_blocked_by_event_dispatcher_running() -> None:
    release = asyncio.Event()
    dispatcher = _dispatcher()
    dispatcher._task = asyncio.create_task(_stubborn(release), name="event-dispatcher")
    dispatcher._started = True
    await asyncio.sleep(0)

    verdict = evaluate_database_gate(_services(event_dispatcher=dispatcher))
    await _finish(release, dispatcher._task)

    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert _source(verdict, "event_dispatcher").detail == "任务仍存活"


async def test_gate_unknown_when_task_reference_lost() -> None:
    retention = _retention()
    retention._started = True
    retention._task = None

    verdict = evaluate_database_gate(_services(chat_retention_task=retention))

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert verdict.error_code == DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE
    assert _source(verdict, "chat_retention_task").detail == "任务引用丢失"


async def test_gate_unknown_when_managed_state_read_fails() -> None:
    tasks = _BrokenTasks()
    await tasks.shutdown(timeout=0)

    verdict = evaluate_database_gate(_services(background_tasks=tasks))

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert _source(verdict, "background_tasks").detail == "状态读取失败"


async def test_gate_unknown_when_runner_state_read_fails() -> None:
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    runner = _BrokenRunner(loop_provider=cast(Any, lambda: None), scheduler=cast(Any, None))

    verdict = evaluate_database_gate(
        _services(background_tasks=tasks, agent_execution_runner=runner)
    )

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert _source(verdict, "agent_execution_runner").status is DatabaseGateStatus.UNKNOWN


async def test_gate_unknown_when_registry_state_read_fails() -> None:
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)

    verdict = evaluate_database_gate(
        _services(background_tasks=tasks, agent_run_registry=_BrokenRegistry())
    )

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert _source(verdict, "agent_run_registry").status is DatabaseGateStatus.UNKNOWN


async def test_gate_unknown_when_retention_state_read_fails() -> None:
    retention = _BrokenRetention(cast(Any, _StubService()))

    verdict = evaluate_database_gate(_services(chat_retention_task=retention))

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert _source(verdict, "chat_retention_task").detail == "状态读取失败"


async def test_gate_unknown_when_manager_missing_but_other_sources_registered() -> None:
    verdict = evaluate_database_gate(_services(agent_execution_runner=_runner()))

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert _source(verdict, "background_tasks").detail == "任务管理器未登记"


async def test_gate_unknown_on_unexpected_service_type() -> None:
    verdict = evaluate_database_gate(_services(event_dispatcher=object()))

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert _source(verdict, "event_dispatcher").detail == "服务类型不可识别"


async def test_gate_unknown_takes_priority_when_mixed_with_blocked() -> None:
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    task = tasks.create(_stubborn(release), name="retained")
    await asyncio.sleep(0)
    await tasks.shutdown(timeout=0)

    verdict = evaluate_database_gate(_services(background_tasks=tasks, event_dispatcher=object()))
    await _finish(release, task)

    assert verdict.status is DatabaseGateStatus.UNKNOWN
    assert verdict.error_code == DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE


async def test_gate_ignores_completed_tasks() -> None:
    tasks = BackgroundTaskManager()
    tasks.create(_noop(), name="finished")
    await asyncio.sleep(0.02)
    await tasks.shutdown(timeout=0)

    verdict = evaluate_database_gate(_services(background_tasks=tasks))

    assert verdict.status is DatabaseGateStatus.CLEAR


async def test_unmanaged_task_blocks_and_clears_after_finish() -> None:
    release = asyncio.Event()
    task = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)

    blocked = evaluate_database_gate(_services())
    assert blocked.status is DatabaseGateStatus.BLOCKED
    assert _source(blocked, "unmanaged_tasks").status is DatabaseGateStatus.BLOCKED
    assert "sse-pump" in blocked.message

    await _finish(release, task)
    assert unmanaged_task_names() == ()
    assert evaluate_database_gate(_services()).status is DatabaseGateStatus.CLEAR


async def test_sealed_tracker_rejects_new_tasks() -> None:
    seal_unmanaged_tasks()
    try:
        with pytest.raises(RuntimeError):
            spawn_unmanaged_task(_noop(), name="late-task")
    finally:
        unseal_unmanaged_tasks()
    assert unmanaged_task_names() == ()


async def test_sse_pump_is_tracked_while_streaming() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def source() -> AsyncIterator[ChatStreamEvent]:
        started.set()
        await release.wait()
        return
        yield  # pragma: no cover - 仅用于声明异步生成器

    stream = _with_heartbeat(source())
    consumer = asyncio.create_task(stream.__anext__())
    await started.wait()
    assert "sse-pump" in unmanaged_task_names()

    release.set()
    with pytest.raises(StopAsyncIteration):
        await consumer
    await stream.aclose()
    assert "sse-pump" not in unmanaged_task_names()


# ---------------------------------------------------------------------------
# Gate 状态与 Shutdown Overall Status 映射
# ---------------------------------------------------------------------------


async def test_clear_gate_disposes_database() -> None:
    database = _FakeDatabase()

    report = await _shutdown(_services(database=database))

    step = next(step for step in report.steps if step.name == "database")
    assert step.status is ShutdownStepStatus.SUCCESS
    assert database.disposed == 1
    assert report.overall_status is ShutdownOverallStatus.SUCCESS


async def test_blocked_gate_skips_dispose_and_reports_incomplete() -> None:
    database = _FakeDatabase()
    release = asyncio.Event()
    task = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)

    report = await _shutdown(_services(database=database))
    await _finish(release, task)

    step = next(step for step in report.steps if step.name == "database")
    assert step.status is ShutdownStepStatus.FAILED
    assert step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
    assert step.message is not None and "数据库关闭被阻断" in step.message
    assert database.disposed == 0
    assert report.incomplete is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_unknown_gate_skips_dispose_and_reports_incomplete() -> None:
    database = _FakeDatabase()

    report = await _shutdown(_services(database=database, event_dispatcher=object()))

    step = next(step for step in report.steps if step.name == "database")
    assert step.status is ShutdownStepStatus.FAILED
    assert step.error_code == DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE
    assert step.message is not None and "任务状态不可判定" in step.message
    assert database.disposed == 0
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_dispose_failure_remains_partial_failure() -> None:
    database = _FakeDatabase(fail=True)

    report = await _shutdown(_services(database=database))

    step = next(step for step in report.steps if step.name == "database")
    assert step.status is ShutdownStepStatus.FAILED
    assert step.error_code == "INTERNAL_ERROR"
    assert database.disposed == 1
    assert report.incomplete is False
    assert report.overall_status is ShutdownOverallStatus.PARTIAL_FAILURE


async def test_blocked_gate_does_not_exceed_timeout() -> None:
    database = _FakeDatabase()
    release = asyncio.Event()
    task = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)

    loop = asyncio.get_running_loop()
    started = loop.time()
    report = await _shutdown(_services(database=database), timeout=0.3)
    elapsed = loop.time() - started
    await _finish(release, task)

    assert elapsed < 1.0
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
    assert database.disposed == 0


async def test_concurrent_shutdown_runs_steps_once() -> None:
    database = _FakeDatabase()
    manager = LifecycleManager(shutdown_timeout=10.0)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    first = asyncio.create_task(manager.shutdown())
    second = asyncio.create_task(manager.shutdown())
    first_report, second_report = await asyncio.gather(first, second)

    assert first_report is second_report
    assert database.disposed == 1
    assert first_report.overall_status is ShutdownOverallStatus.SUCCESS

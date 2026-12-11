"""E13-B03-04：后台任务失败汇总进 ShutdownReport。

覆盖：任务异常/超时进入报告、空快照、Runner 超时、Step 成功但任务失败、
INCOMPLETE 不被覆盖、正常取消不计失败、去重、敏感信息与 JSON 序列化。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast

import pytest

from bootstrap import shutdown as shutdown_module
from bootstrap.service_registry import ServiceRegistry
from bootstrap.shutdown import collect_background_task_failures, register_shutdown_steps
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import (
    ShutdownOverallStatus,
    ShutdownReport,
    ShutdownStepStatus,
    ShutdownTaskFailure,
)
from core.tasks import BackgroundTaskManager
from modules.agent_runtime.worker import AgentExecutionRunner


async def _noop() -> None:
    return None


async def _stubborn(release: asyncio.Event) -> None:
    """忽略取消，直到显式释放。"""

    while not release.is_set():
        try:
            await release.wait()
        except asyncio.CancelledError:
            continue


async def _failing(secret: str = "") -> None:
    raise RuntimeError(f"password={secret} dsn=postgresql://user:secret@db/app")


async def _started_manager(*, shutdown_timeout: float = 10.0) -> LifecycleManager:
    manager = LifecycleManager(shutdown_timeout=shutdown_timeout)
    manager.register_shutdown_step("noop", _noop)
    await manager.startup()
    return manager


def _services() -> ServiceRegistry:
    return ServiceRegistry()


async def test_task_failure_enters_report_with_generic_message() -> None:
    tasks = BackgroundTaskManager()
    tasks.create(_failing("hunter2"), name="agent-recovery-sweep")
    await asyncio.sleep(0.05)

    services = _services()
    services.register("background_tasks", tasks)
    manager = LifecycleManager(shutdown_timeout=10.0)
    register_shutdown_steps(manager, services=services)
    await manager.startup()

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.PARTIAL_FAILURE
    assert report.steps[2].status is ShutdownStepStatus.SUCCESS
    assert len(report.task_failures) == 1
    failure = report.task_failures[0]
    assert failure.task_name == "agent-recovery-sweep"
    assert failure.failure_type == "RuntimeError"
    assert failure.error_code == "TASK_FAILED"
    assert failure.timed_out is False
    assert failure.message == "后台任务执行失败"
    serialized = json.dumps(report.to_dict())
    assert "hunter2" not in serialized
    assert "postgresql://" not in serialized
    assert report.failed_task_count == 1
    assert report.timed_out_task_count == 0


async def test_task_timeout_enters_report_and_marks_incomplete() -> None:
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    tasks.create(_stubborn(release), name="chat-loop:1")
    await asyncio.sleep(0.05)
    await tasks.shutdown(timeout=0.05)

    services = _services()
    services.register("background_tasks", tasks)
    manager = await _started_manager()
    manager.set_shutdown_task_collector(lambda: collect_background_task_failures(services))

    report = await manager.shutdown()
    release.set()
    await asyncio.sleep(0.05)

    assert len(report.task_failures) == 1
    failure = report.task_failures[0]
    assert failure.task_name == "chat-loop:1"
    assert failure.error_code == "TASK_TIMEOUT"
    assert failure.timed_out is True
    assert report.timed_out_task_count == 1
    assert report.incomplete is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_empty_failures_produce_empty_task_snapshot() -> None:
    tasks = BackgroundTaskManager()
    services = _services()
    services.register("background_tasks", tasks)
    manager = await _started_manager()
    manager.set_shutdown_task_collector(lambda: collect_background_task_failures(services))

    report = await manager.shutdown()

    assert report.task_failures == ()
    assert report.failed_task_count == 0
    assert report.timed_out_task_count == 0
    assert report.overall_status is ShutdownOverallStatus.SUCCESS


async def test_runner_stop_timeouts_enter_report() -> None:
    release = asyncio.Event()
    runner = AgentExecutionRunner(
        loop_provider=lambda: cast(Any, None),
        scheduler=cast(Any, None),
    )
    stubborn = asyncio.create_task(_stubborn(release), name="agent-loop:instance-1")
    runner._children.add(stubborn)
    await asyncio.sleep(0.05)
    await runner.stop(timeout=0.05)
    assert runner.stop_timeouts == ("agent-loop:instance-1",)

    services = _services()
    services.register("agent_execution_runner", runner)
    manager = await _started_manager()
    manager.set_shutdown_task_collector(lambda: collect_background_task_failures(services))

    report = await manager.shutdown()
    release.set()
    await asyncio.sleep(0.05)

    assert len(report.task_failures) == 1
    assert report.task_failures[0].task_name == "agent-loop:instance-1"
    assert report.task_failures[0].timed_out is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE


async def test_incomplete_status_is_not_overridden_by_failures() -> None:
    async def slow() -> None:
        await asyncio.sleep(5)

    manager = LifecycleManager(shutdown_timeout=0.05)
    manager.register_shutdown_step("slow", slow)
    manager.register_shutdown_step("never", _noop)
    await manager.startup()
    manager.set_shutdown_task_collector(
        lambda: (ShutdownTaskFailure("worker", "RuntimeError", "TASK_FAILED", "后台任务执行失败"),)
    )

    report = await manager.shutdown()

    assert report.incomplete is True
    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
    assert len(report.task_failures) == 1
    assert [step.name for step in report.skipped_steps] == ["never"]


async def test_cancelled_task_is_not_counted_as_failure() -> None:
    tasks = BackgroundTaskManager()
    tasks.create(asyncio.sleep(10), name="pending-task")
    await asyncio.sleep(0)

    services = _services()
    services.register("background_tasks", tasks)
    manager = LifecycleManager(shutdown_timeout=10.0)
    register_shutdown_steps(manager, services=services)
    await manager.startup()

    report = await manager.shutdown()

    assert report.task_failures == ()
    assert report.failed_task_count == 0
    assert report.timed_out_task_count == 0


async def test_duplicate_failure_events_are_deduplicated() -> None:
    duplicate = ShutdownTaskFailure(
        "chat-loop:1", "RuntimeError", "TASK_FAILED", "后台任务执行失败"
    )
    manager = await _started_manager()
    manager.set_shutdown_task_collector(lambda: (duplicate, duplicate))

    report = await manager.shutdown()

    assert len(report.task_failures) == 1
    assert report.failed_task_count == 1


class _RecordingRunner(AgentExecutionRunner):
    """记录 stop 收到的 timeout 参数，并可按需消耗预算或报告超时。"""

    def __init__(self) -> None:
        super().__init__(loop_provider=cast(Any, lambda: None), scheduler=cast(Any, None))
        self.timeouts: list[float] = []
        self.consume = 0.0
        self.release: asyncio.Event | None = None
        self.report_timeout = False

    async def stop(self, *, timeout: float = 5.0) -> None:
        self.timeouts.append(timeout)
        if self.release is not None:
            await self.release.wait()
        elif self.consume:
            await asyncio.sleep(self.consume)
        if self.report_timeout:
            self._stop_timeouts = ("agent-loop:instance-1",)


class _RecordingTasks(BackgroundTaskManager):
    """记录 shutdown 收到的 timeout 参数，其余行为保持基类语义。"""

    def __init__(self) -> None:
        super().__init__()
        self.timeouts: list[float | None] = []

    async def shutdown(self, *, timeout: float | None = None) -> None:
        self.timeouts.append(timeout)
        await super().shutdown(timeout=timeout)


def _services_with(
    *, runner: AgentExecutionRunner | None = None, tasks: BackgroundTaskManager | None = None
) -> ServiceRegistry:
    services = ServiceRegistry()
    if runner is not None:
        services.register("agent_execution_runner", runner)
    if tasks is not None:
        services.register("background_tasks", tasks)
    return services


async def _shutdown_with(services: ServiceRegistry, *, timeout: float = 10.0) -> ShutdownReport:
    manager = LifecycleManager(shutdown_timeout=timeout)
    register_shutdown_steps(manager, services=services)
    await manager.startup()
    return await manager.shutdown()


def test_step_timeout_exceeds_shared_background_budget() -> None:
    assert shutdown_module.BACKGROUND_TASK_BUDGET == shutdown_module.BACKGROUND_TASK_TIMEOUT * 2
    assert shutdown_module.SHUTDOWN_STEP_TIMEOUT > shutdown_module.BACKGROUND_TASK_BUDGET


async def test_tasks_receive_remaining_budget_after_fast_runner() -> None:
    runner = _RecordingRunner()
    tasks = _RecordingTasks()

    report = await _shutdown_with(_services_with(runner=runner, tasks=tasks))

    assert report.overall_status is ShutdownOverallStatus.SUCCESS
    assert 2.9 <= runner.timeouts[0] <= 3.0
    assert tasks.timeouts[0] is not None
    assert 2.9 <= tasks.timeouts[0] <= 3.0
    assert runner.timeouts[0] + tasks.timeouts[0] <= 6.0 + 0.001


async def test_tasks_timeout_reflects_budget_consumed_by_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.2)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.4)
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 1.0)
    runner = _RecordingRunner()
    runner.consume = 0.25
    tasks = _RecordingTasks()

    await _shutdown_with(_services_with(runner=runner, tasks=tasks))

    assert 0.19 <= runner.timeouts[0] <= 0.2
    assert tasks.timeouts[0] is not None
    assert 0.05 <= tasks.timeouts[0] < 0.2
    assert runner.timeouts[0] + tasks.timeouts[0] <= 0.4 + 0.001


async def test_blocked_internal_stop_is_cut_by_step_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.15)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.3)
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 0.4)
    runner = _RecordingRunner()
    runner.release = asyncio.Event()

    loop = asyncio.get_running_loop()
    started = loop.time()
    report = await _shutdown_with(_services_with(runner=runner), timeout=5.0)
    elapsed = loop.time() - started
    runner.release.set()
    await asyncio.sleep(0)

    step = next(step for step in report.steps if step.name == "background_tasks")
    assert step.status is ShutdownStepStatus.TIMEOUT
    assert step.error_code == "STEP_TIMEOUT"
    assert report.overall_status is not ShutdownOverallStatus.SUCCESS
    assert elapsed < 1.0


async def test_internal_deadline_respects_global_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 7.0)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 6.0)
    runner = _RecordingRunner()
    runner.release = asyncio.Event()

    loop = asyncio.get_running_loop()
    started = loop.time()
    report = await _shutdown_with(_services_with(runner=runner), timeout=0.2)
    elapsed = loop.time() - started
    runner.release.set()
    await asyncio.sleep(0)

    step = next(step for step in report.steps if step.name == "background_tasks")
    assert step.status is ShutdownStepStatus.TIMEOUT
    assert step.error_code == "SHUTDOWN_TIMEOUT"
    assert report.incomplete is True
    assert elapsed < 1.0


async def test_runner_timeout_gives_tasks_zero_budget_and_reports_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.1)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.2)
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 0.5)
    runner = _RecordingRunner()
    runner.consume = 0.3
    runner.report_timeout = True
    tasks = _RecordingTasks()

    report = await _shutdown_with(_services_with(runner=runner, tasks=tasks), timeout=5.0)

    assert tasks.timeouts[0] == 0.0
    assert any(failure.task_name == "agent-loop:instance-1" for failure in report.task_failures)
    assert report.overall_status is not ShutdownOverallStatus.SUCCESS


async def test_tasks_timeout_does_not_report_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_TIMEOUT", 0.1)
    monkeypatch.setattr(shutdown_module, "BACKGROUND_TASK_BUDGET", 0.2)
    monkeypatch.setattr(shutdown_module, "SHUTDOWN_STEP_TIMEOUT", 0.5)
    release = asyncio.Event()
    tasks = _RecordingTasks()
    tasks.create(_stubborn(release), name="chat-loop:9")
    await asyncio.sleep(0.02)

    report = await _shutdown_with(_services_with(tasks=tasks), timeout=5.0)
    release.set()
    await asyncio.sleep(0.05)

    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
    assert any(failure.task_name == "chat-loop:9" for failure in report.task_failures)


async def test_normal_shutdown_keeps_registered_step_order() -> None:
    report = await _shutdown_with(ServiceRegistry())

    assert [step.name for step in report.steps] == [
        "auth",
        "events",
        "background_tasks",
        "database",
        "flush_logging",
    ]
    assert report.overall_status is ShutdownOverallStatus.SUCCESS


async def test_new_report_fields_are_json_serializable() -> None:
    duplicate = ShutdownTaskFailure(
        "worker", "TimeoutError", "TASK_TIMEOUT", "后台任务未在关闭期限内结束", True
    )
    manager = await _started_manager()
    manager.set_shutdown_task_collector(lambda: (duplicate,))

    report = await manager.shutdown()
    payload = json.loads(json.dumps(report.to_dict()))

    assert payload["task_failures"][0]["task_name"] == "worker"
    assert payload["task_failures"][0]["timed_out"] is True
    assert payload["failed_task_count"] == 0
    assert payload["timed_out_task_count"] == 1
    assert payload["overall_status"] == "INCOMPLETE"
    assert "failed_steps" in payload
    assert "skipped_steps" in payload

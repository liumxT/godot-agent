"""E13-B03-03-3-02：Shutdown 取消安全与收敛集成测试。

部分用例使用真实 LifecycleManager + 真实 Shutdown 步骤编排 + 真实 SQLite，
验证外部取消后的收敛、重试与 Database Dispose 语义；其余用例覆盖 SSE 断开、
顽固 pump/loop 的有界清理、临时 Future 收敛与 fallback 任务门控观测。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.api import chat as chat_api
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
from core.security.tokens import utcnow
from core.tasks import (
    BackgroundTaskManager,
    spawn_unmanaged_task,
    unmanaged_task_names,
)
from infrastructure.database.service import DatabaseService
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.chat import agent_runner as runner_module
from modules.chat import service as chat_service_module
from modules.chat.agent_runner import ChatAgentRunner, ChatAgentRunPlan
from modules.chat.models import CHAT_MESSAGE_FAILED
from modules.chat.service import ChatService, ChatTurnPlan
from modules.chat.streaming import CHAT_EVENT_CANCELLED, CHAT_EVENT_FAILED, CHAT_EVENT_STARTED

# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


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


class _BlockingDatabase(DatabaseService):
    """真实 SQLite Dispose 前阻塞，供外部取消。"""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()
        self.calls = 0

    async def dispose(self) -> None:
        self.calls += 1
        self.started.set()
        await self.proceed.wait()
        await super().dispose()


class _FakeEvent:
    def to_sse(self) -> str:
        return "event: chat.started\n\n"


class _StubbornSource:
    """永不主动结束、忽略取消的 SSE 事件源。"""

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release

    def __aiter__(self) -> _StubbornSource:
        return self

    async def __anext__(self) -> Any:
        while not self._release.is_set():
            try:
                await self._release.wait()
            except asyncio.CancelledError:
                continue
        raise StopAsyncIteration


class _NeverStream:
    def __init__(self) -> None:
        self.closed = False

    def __aiter__(self) -> _NeverStream:
        return self

    async def __anext__(self) -> Any:
        await asyncio.Event().wait()
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


class _FakeLoop:
    def run(self, instance_id: str, **kwargs: Any) -> Any:
        async def _forever() -> None:
            await asyncio.Event().wait()

        return _forever()


class _FakeEvents:
    async def list_after(self, instance_id: str, *, after_sequence: int = 0) -> list[Any]:
        return []


class _FakeInstances:
    async def get(self, instance_id: str) -> Any:
        return SimpleNamespace(status="RUNNING")


class _FakeLifecycle:
    async def stop(self, instance_id: str, *, reason: str | None = None) -> None:
        return None


class _ChatRecorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def finalize_agent_turn(self, plan: ChatTurnPlan, **kwargs: Any) -> None:
        self.calls.append(kwargs)


def _runner(
    *,
    tasks: BackgroundTaskManager | None = None,
    chat: _ChatRecorder | None = None,
) -> ChatAgentRunner:
    runner = ChatAgentRunner.__new__(ChatAgentRunner)
    runner._task_manager = tasks
    runner._run_registry = AgentInstanceRunRegistry()
    runner._chat = chat or _ChatRecorder()
    runner._loop = _FakeLoop()
    runner._events = _FakeEvents()
    runner._instances = _FakeInstances()
    runner._lifecycle = _FakeLifecycle()
    runner._prepare_failures = {}
    runner._write_snapshots = {}
    runner._usage = {}
    runner._clock = utcnow
    return runner


def _plan(*, cancel_event: asyncio.Event | None = None) -> ChatTurnPlan:
    return ChatTurnPlan(
        session=cast(Any, SimpleNamespace(session_id="s1", client_id="c1")),
        assistant_message_id="msg_1",
        cancel_event=cancel_event,
    )


def _run() -> ChatAgentRunPlan:
    return ChatAgentRunPlan(
        session_id="s1",
        project_id="p1",
        client_id="c1",
        instance_id="inst-1",
        task_id="task-1",
        attempt_id="attempt-1",
    )


def _settings(tmp_path: Path) -> Settings:
    database = tmp_path / "data" / "cancel.db"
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


# ---------------------------------------------------------------------------
# 真实 LifecycleManager + 真实 SQLite：外部取消与重试
# ---------------------------------------------------------------------------


async def test_real_shutdown_cancel_then_retry_completes(tmp_path: Path) -> None:
    database = _BlockingDatabase(_settings(tmp_path))
    await database.initialize()
    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    request = asyncio.create_task(manager.shutdown())
    await database.started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    # 取消未被吞掉，也没有生成任何“成功”报告；Dispose 尚未完成。
    assert manager.last_shutdown_report is None
    assert manager.shutdown_cancelled is True
    assert manager.state is LifecycleState.STOPPING
    assert database.calls == 1
    assert database.is_initialized is True

    database.proceed.set()
    report = await asyncio.wait_for(manager.shutdown(), timeout=10)

    assert report.overall_status is ShutdownOverallStatus.SUCCESS
    assert report.cancellation_requested is True
    assert _step(report, "database").status is ShutdownStepStatus.SUCCESS
    assert manager.state is LifecycleState.STOPPED
    assert database.is_initialized is False
    # 重试复用同一份报告，不再重复执行已完成的关闭步骤。
    assert await manager.shutdown() is report
    assert database.calls == 2

    await database.dispose()


async def test_real_shutdown_cancel_does_not_report_dispose_success(tmp_path: Path) -> None:
    database = _BlockingDatabase(_settings(tmp_path))
    await database.initialize()
    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    request = asyncio.create_task(manager.shutdown())
    await database.started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    # 不误报 SUCCESS：没有 frozen 报告，Dispose 状态保持可重试。
    assert manager.last_shutdown_report is None
    assert database.is_initialized is True

    database.proceed.set()
    report = await asyncio.wait_for(manager.shutdown(), timeout=10)
    assert report.succeeded is True
    assert database.is_initialized is False

    await database.dispose()


async def test_concurrent_shutdown_keeps_gate_blocking(tmp_path: Path, monkeypatch) -> None:
    _short_budgets(monkeypatch)
    database = DatabaseService(_settings(tmp_path))
    await database.initialize()
    release = asyncio.Event()
    pump = spawn_unmanaged_task(_stubborn(release), name="sse-pump")
    await asyncio.sleep(0)

    manager = LifecycleManager(shutdown_timeout=10)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()
    try:
        first = asyncio.create_task(manager.shutdown())
        second = asyncio.create_task(manager.shutdown())
        reports = await asyncio.wait_for(asyncio.gather(first, second), timeout=15)
        await _finish(release, pump)

        assert reports[0] is reports[1]
        assert reports[0].overall_status is ShutdownOverallStatus.INCOMPLETE
        database_step = _step(reports[0], "database")
        assert database_step.status is ShutdownStepStatus.FAILED
        assert database_step.error_code == DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS
        assert database.is_initialized is True
        assert manager.state is LifecycleState.STOPPED
    finally:
        await _finish(release, pump)
        await database.dispose()


# ---------------------------------------------------------------------------
# SSE 断开与有界清理
# ---------------------------------------------------------------------------


async def test_sse_handler_exits_within_budget_after_disconnect(monkeypatch) -> None:
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(chat_api, "SSE_PUMP_SETTLE_TIMEOUT", 0.5)
    release = asyncio.Event()

    async def source() -> AsyncIterator[Any]:
        yield _FakeEvent()
        await release.wait()

    async def consume() -> None:
        async for _ in chat_api._with_heartbeat(source()):
            pass

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.05)

    loop = asyncio.get_running_loop()
    began = loop.time()
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=3)
    assert loop.time() - began < 2.0

    release.set()
    await asyncio.sleep(0.05)


async def test_stubborn_pump_does_not_block_forever(monkeypatch) -> None:
    monkeypatch.setattr(chat_api, "SSE_PUMP_SETTLE_TIMEOUT", 0.5)
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 0.01)
    release = asyncio.Event()
    stream = chat_api._with_heartbeat(cast(Any, _StubbornSource(release)))

    first = await stream.__anext__()
    assert first == ": keep-alive\n\n"
    assert "sse-pump" in unmanaged_task_names()

    loop = asyncio.get_running_loop()
    began = loop.time()
    await asyncio.wait_for(stream.aclose(), timeout=3)
    assert loop.time() - began < 2.0

    # 超时后仍活跃：Gate 继续阻断，引用未丢失。
    assert "sse-pump" in unmanaged_task_names()
    assert evaluate_database_gate(_services()).status is DatabaseGateStatus.BLOCKED

    release.set()
    await asyncio.sleep(0.05)
    assert unmanaged_task_names() == ()


# ---------------------------------------------------------------------------
# 顽固 loop task 与 Gate 观测
# ---------------------------------------------------------------------------


async def test_stubborn_loop_task_observed_by_gate(monkeypatch) -> None:
    monkeypatch.setattr(runner_module, "STREAM_TASK_SETTLE_TIMEOUT", 0.1)
    release = asyncio.Event()
    stubborn = spawn_unmanaged_task(_stubborn(release), name="chat-agent-loop-inst-1")
    await asyncio.sleep(0)

    runner = _runner()
    chat = cast(_ChatRecorder, runner._chat)

    def fake_spawn(instance_id: str, coro: Any) -> asyncio.Task[Any]:
        coro.close()
        return stubborn

    runner._spawn_loop = fake_spawn  # type: ignore[method-assign]
    cancel_event = asyncio.Event()
    cancel_event.set()

    events = [event async for event in runner.stream(_plan(cancel_event=cancel_event), _run())]

    assert [event.type for event in events] == [CHAT_EVENT_STARTED, CHAT_EVENT_CANCELLED]
    assert chat.calls[-1]["status"] == "CANCELLED"
    # 顽固任务超时后仍被 Gate 观测，未丢失引用。
    assert "chat-agent-loop-inst-1" in unmanaged_task_names()
    verdict = evaluate_database_gate(_services())
    assert verdict.status is DatabaseGateStatus.BLOCKED
    assert any(item.source == "unmanaged_tasks" for item in verdict.blocked_sources)

    await _finish(release, stubborn)


# ---------------------------------------------------------------------------
# 临时 Future 收敛
# ---------------------------------------------------------------------------


async def test_next_or_cancel_leaves_no_pending_future() -> None:
    service = ChatService.__new__(ChatService)
    stream = _NeverStream()
    cancel_event = asyncio.Event()

    request = asyncio.create_task(service._next_or_cancel(stream, cancel_event))
    await asyncio.sleep(0.02)
    assert any(task.get_name() == "chat-stream-next" for task in asyncio.all_tasks())

    cancel_event.set()
    result = await asyncio.wait_for(request, timeout=3)
    await asyncio.sleep(0)

    assert result is chat_service_module._CANCELLED
    assert stream.closed is True
    assert not any(task.get_name().startswith("chat-stream-") for task in asyncio.all_tasks())
    assert unmanaged_task_names() == ()


# ---------------------------------------------------------------------------
# Fallback 任务与 Stream 启动失败
# ---------------------------------------------------------------------------


async def test_fallback_task_is_observed_by_gate() -> None:
    registry = AgentInstanceRunRegistry()
    release = asyncio.Event()

    async def work() -> None:
        await release.wait()

    token = registry.try_claim("inst-9")
    assert token is not None
    task = registry.run(instance_id="inst-9", token=token, coro=work())
    await asyncio.sleep(0)

    verdict = evaluate_database_gate(_services())
    assert verdict.status is DatabaseGateStatus.BLOCKED
    unmanaged = next(item for item in verdict.sources if item.source == "unmanaged_tasks")
    assert unmanaged.status is DatabaseGateStatus.BLOCKED
    assert "agent-loop-inst-9" in unmanaged.detail

    await _finish(release, task)
    assert unmanaged_task_names() == ()


async def test_chat_stream_spawn_failure_with_closed_manager() -> None:
    tasks = BackgroundTaskManager()
    await tasks.shutdown(timeout=0)
    chat = _ChatRecorder()
    runner = _runner(tasks=tasks, chat=chat)

    events = [event async for event in runner.stream(_plan(), _run())]

    assert [event.type for event in events] == [CHAT_EVENT_STARTED, CHAT_EVENT_FAILED]
    assert events[-1].payload["error_code"] == "AGENT_STREAM_START_FAILED"
    assert runner._run_registry.active_instances == ()
    assert chat.calls[-1]["status"] == CHAT_MESSAGE_FAILED
    assert chat.calls[-1]["error_code"] == "AGENT_STREAM_START_FAILED"
    assert unmanaged_task_names() == ()

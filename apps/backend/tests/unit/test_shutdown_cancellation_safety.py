"""E13-B03-03-3-02：Shutdown 取消安全与收敛单元测试。

覆盖 LifecycleManager 外部取消收敛、Stream 取消吞噬、有界清理、
临时 Future 收敛、fallback 裸任务登记与 Stream 启动失败收尾。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.api import chat as chat_api
from bootstrap.service_registry import ServiceRegistry
from bootstrap.shutdown import DatabaseGateStatus, evaluate_database_gate, register_shutdown_steps
from core.errors import AgentStateInvalid
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import ShutdownOverallStatus
from core.lifecycle.states import LifecycleState
from core.security.tokens import utcnow
from core.tasks import (
    BackgroundTaskManager,
    seal_unmanaged_tasks,
    unmanaged_task_names,
    unseal_unmanaged_tasks,
)
from infrastructure.database.service import DatabaseService
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.chat import agent_runner as runner_module
from modules.chat import service as chat_service_module
from modules.chat.agent_runner import ChatAgentRunner, ChatAgentRunPlan
from modules.chat.models import CHAT_MESSAGE_FAILED
from modules.chat.service import ChatService, ChatTurnPlan
from modules.chat.streaming import (
    CHAT_EVENT_CANCELLED,
    CHAT_EVENT_FAILED,
    CHAT_EVENT_STARTED,
    ChatStreamEvent,
)

# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


async def _noop() -> None:
    return None


async def _wait_forever() -> None:
    await asyncio.Event().wait()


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


class _BlockingStep:
    """关闭步骤：进入后阻塞，供外部取消。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def __call__(self) -> None:
        self.calls += 1
        self.started.set()
        await self.release.wait()


class _BlockingTasks(BackgroundTaskManager):
    """真实关闭步骤编排中的后台任务步骤：阻塞到外部放行。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()

    async def shutdown(self, *, timeout: float | None = None) -> None:
        self.started.set()
        await self.proceed.wait()
        await super().shutdown(timeout=timeout)


class _CancellableDatabase(DatabaseService):
    """Dispose 可被取消且保留重试能力。"""

    def __init__(self) -> None:
        self.dispose_calls = 0
        self.completed = 0
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()

    async def dispose(self) -> None:
        self.dispose_calls += 1
        self.started.set()
        await self.proceed.wait()
        self.completed += 1


# ---------------------------------------------------------------------------
# A. LifecycleManager 外部取消收敛（R-L1 / R-L2）
# ---------------------------------------------------------------------------


async def test_shutdown_cancel_during_background_step_is_propagated() -> None:
    tasks = _BlockingTasks()
    manager = LifecycleManager(shutdown_timeout=5)
    register_shutdown_steps(manager, services=_services(background_tasks=tasks))
    await manager.startup()

    request = asyncio.create_task(manager.shutdown())
    await tasks.started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    # 取消语义：不生成报告、不记 SUCCESS、状态保留 STOPPING 但可重试。
    assert manager.last_shutdown_report is None
    assert manager.shutdown_cancelled is True
    assert manager.state is LifecycleState.STOPPING

    tasks.proceed.set()
    report = await asyncio.wait_for(manager.shutdown(), timeout=5)

    assert report.overall_status is ShutdownOverallStatus.SUCCESS
    assert report.cancellation_requested is True
    assert manager.last_shutdown_report is report
    assert manager.state is LifecycleState.STOPPED
    assert manager.shutdown_cancelled is False


async def test_shutdown_cancel_during_database_dispose_is_not_success() -> None:
    database = _CancellableDatabase()
    manager = LifecycleManager(shutdown_timeout=5)
    register_shutdown_steps(manager, services=_services(database=database))
    await manager.startup()

    request = asyncio.create_task(manager.shutdown())
    await database.started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert database.completed == 0
    assert manager.last_shutdown_report is None
    assert manager.shutdown_cancelled is True

    database.proceed.set()
    report = await asyncio.wait_for(manager.shutdown(), timeout=5)

    assert database.completed == 1
    assert report.overall_status is ShutdownOverallStatus.SUCCESS
    assert report.cancellation_requested is True
    assert manager.state is LifecycleState.STOPPED


async def test_shutdown_state_is_retryable_after_cancel() -> None:
    step = _BlockingStep()
    manager = LifecycleManager(shutdown_timeout=5)
    manager.register_shutdown_step("gate", step, timeout=5)
    await manager.startup()

    request = asyncio.create_task(manager.shutdown())
    await step.started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    # 未永久停留在 STOPPING：重试可完成并进入 STOPPED。
    assert manager.state is LifecycleState.STOPPING
    step.release.set()
    report = await asyncio.wait_for(manager.shutdown(), timeout=2)
    assert report.succeeded is True
    assert manager.state is LifecycleState.STOPPED
    assert step.calls == 2


async def test_shutdown_lock_released_after_cancel() -> None:
    step = _BlockingStep()
    manager = LifecycleManager(shutdown_timeout=5)
    manager.register_shutdown_step("gate", step, timeout=5)
    await manager.startup()

    request = asyncio.create_task(manager.shutdown())
    await step.started.wait()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert manager._shutdown_lock.locked() is False

    step.release.set()
    report = await asyncio.wait_for(manager.shutdown(), timeout=2)
    assert report.succeeded is True


async def test_concurrent_waiter_gets_consistent_report_after_cancel() -> None:
    step = _BlockingStep()
    manager = LifecycleManager(shutdown_timeout=5)
    manager.register_shutdown_step("gate", step, timeout=5)
    await manager.startup()

    first = asyncio.create_task(manager.shutdown())
    await step.started.wait()
    second = asyncio.create_task(manager.shutdown())
    await asyncio.sleep(0.01)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    step.release.set()
    report = await asyncio.wait_for(second, timeout=3)

    assert report.overall_status is ShutdownOverallStatus.SUCCESS
    assert report.cancellation_requested is True
    assert manager.last_shutdown_report is report
    assert manager.state is LifecycleState.STOPPED


# ---------------------------------------------------------------------------
# B. _swallow 取消语义（R-S1）
# ---------------------------------------------------------------------------


async def test_swallow_absorbs_inner_cancellation() -> None:
    task = asyncio.create_task(_wait_forever())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)

    assert await runner_module._swallow(task) is True


async def test_swallow_propagates_current_task_cancellation() -> None:
    release = asyncio.Event()
    stubborn = asyncio.create_task(_stubborn(release))

    async def wait_swallow() -> bool:
        return await runner_module._swallow(stubborn)

    waiter = asyncio.create_task(wait_swallow())
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert waiter.cancelled()

    await _finish(release, stubborn)


async def test_swallow_timeout_is_not_treated_as_done() -> None:
    release = asyncio.Event()
    stubborn = asyncio.create_task(_stubborn(release))

    assert await runner_module._swallow(stubborn, timeout=0.02) is False
    assert stubborn.done() is False

    await _finish(release, stubborn)


# ---------------------------------------------------------------------------
# C. Stream / SSE finally 有界等待（R-S2）
# ---------------------------------------------------------------------------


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
    def __init__(self) -> None:
        self.stops: list[tuple[str, str | None]] = []

    async def stop(self, instance_id: str, *, reason: str | None = None) -> None:
        self.stops.append((instance_id, reason))


class _ChatRecorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def finalize_agent_turn(self, plan: ChatTurnPlan, **kwargs: Any) -> None:
        self.calls.append(kwargs)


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


async def test_stream_cleanup_is_bounded_for_stubborn_loop(monkeypatch) -> None:
    monkeypatch.setattr(runner_module, "STREAM_TASK_SETTLE_TIMEOUT", 0.05)
    release = asyncio.Event()
    tasks = BackgroundTaskManager()
    stubborn = tasks.create(_stubborn(release), name="chat-agent-loop-inst-1")
    # 先让顽固任务真正进入等待，避免“尚未启动即被取消”的伪取消。
    await asyncio.sleep(0)
    runner = _runner(tasks=tasks)

    def fake_spawn(instance_id: str, coro: Any) -> asyncio.Task[Any]:
        coro.close()
        return stubborn

    runner._spawn_loop = fake_spawn  # type: ignore[method-assign]
    cancel_event = asyncio.Event()
    cancel_event.set()
    chunk: list[ChatStreamEvent] = []

    loop = asyncio.get_running_loop()
    began = loop.time()
    async for event in runner.stream(_plan(cancel_event=cancel_event), _run()):
        chunk.append(event)
    elapsed = loop.time() - began

    assert elapsed < 1.0
    assert [event.type for event in chunk] == [CHAT_EVENT_STARTED, CHAT_EVENT_CANCELLED]
    # 超时不得被当作任务结束：引用仍由受管器持有，Gate 可观测。
    assert tasks.active_task_names == ("chat-agent-loop-inst-1",)
    assert runner._chat.calls[-1]["status"] == "CANCELLED"

    await _finish(release, stubborn)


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


async def test_heartbeat_cleanup_is_bounded_for_stubborn_pump(monkeypatch) -> None:
    monkeypatch.setattr(chat_api, "SSE_PUMP_SETTLE_TIMEOUT", 0.05)
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 0.01)
    release = asyncio.Event()
    stream = chat_api._with_heartbeat(cast(Any, _StubbornSource(release)))

    first = await stream.__anext__()
    assert first == ": keep-alive\n\n"
    assert "sse-pump" in unmanaged_task_names()

    loop = asyncio.get_running_loop()
    began = loop.time()
    await asyncio.wait_for(stream.aclose(), timeout=2)
    elapsed = loop.time() - began

    assert elapsed < 1.0
    # 超时后仍存活：Gate 必须继续阻断数据库释放。
    assert "sse-pump" in unmanaged_task_names()
    verdict = evaluate_database_gate(_services())
    assert verdict.status is DatabaseGateStatus.BLOCKED

    release.set()
    await asyncio.sleep(0.05)
    assert unmanaged_task_names() == ()


# ---------------------------------------------------------------------------
# D. _next_or_cancel 临时 Future 收敛（R-S3）
# ---------------------------------------------------------------------------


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


def _chat_service() -> ChatService:
    return ChatService.__new__(ChatService)


async def test_next_or_cancel_settles_temporary_tasks() -> None:
    service = _chat_service()
    source = _NeverStream()
    cancel_event = asyncio.Event()

    async def trigger() -> None:
        await asyncio.sleep(0.01)
        cancel_event.set()

    trigger_task = asyncio.create_task(trigger())
    result = await service._next_or_cancel(source, cancel_event)
    await trigger_task
    await asyncio.sleep(0)

    assert result is chat_service_module._CANCELLED
    assert source.closed is True
    assert unmanaged_task_names() == ()


async def test_next_or_cancel_propagates_external_cancellation() -> None:
    service = _chat_service()
    source = _NeverStream()
    waiter = asyncio.create_task(service._next_or_cancel(source, asyncio.Event()))
    await asyncio.sleep(0.02)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert waiter.cancelled()

    await asyncio.sleep(0.02)
    assert unmanaged_task_names() == ()


# ---------------------------------------------------------------------------
# E. Fallback task 登记（R-B4 / R-W3）
# ---------------------------------------------------------------------------


async def test_registry_fallback_task_is_tracked() -> None:
    registry = AgentInstanceRunRegistry()
    release = asyncio.Event()

    async def work() -> None:
        await release.wait()

    token = registry.try_claim("inst-1")
    assert token is not None
    task = registry.run(instance_id="inst-1", token=token, coro=work())
    await asyncio.sleep(0)

    assert "agent-loop-inst-1" in unmanaged_task_names()
    assert registry.active_instances == ("inst-1",)

    await _finish(release, task)
    assert unmanaged_task_names() == ()
    assert registry.active_instances == ()


async def test_failed_task_fallback_is_tracked() -> None:
    runner = _runner()
    task = runner._failed_task(AgentStateInvalid("该 Agent 实例正在其他路径执行"), "inst-2")

    # 任务尚未运行即应登记，任务 done 之前引用不得丢失。
    assert "chat-agent-loop-failed-inst-2" in unmanaged_task_names()
    with pytest.raises(AgentStateInvalid):
        await task
    await asyncio.sleep(0)
    assert unmanaged_task_names() == ()


async def test_spawn_loop_claim_conflict_fallback_is_tracked() -> None:
    runner = _runner()
    token = runner._run_registry.try_claim("inst-3")
    assert token is not None

    task = runner._spawn_loop("inst-3", _noop())

    assert "chat-agent-loop-failed-inst-3" in unmanaged_task_names()
    with pytest.raises(AgentStateInvalid):
        await task
    await asyncio.sleep(0)
    assert unmanaged_task_names() == ()


async def test_sealed_tracker_rejects_fallback_spawn() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("inst-1")
    assert token is not None

    seal_unmanaged_tasks()
    try:
        with pytest.raises(RuntimeError):
            registry.run(instance_id="inst-1", token=token, coro=_noop())
        assert registry.active_instances == ()

        runner = _runner()
        with pytest.raises(RuntimeError):
            runner._failed_task(AgentStateInvalid("busy"), "inst-4")
    finally:
        unseal_unmanaged_tasks()

    assert unmanaged_task_names() == ()


# ---------------------------------------------------------------------------
# F. Stream 启动失败（R-S6）
# ---------------------------------------------------------------------------


async def test_stream_start_failure_releases_claim_and_finalizes() -> None:
    chat = _ChatRecorder()
    runner = _runner(chat=chat)
    seal_unmanaged_tasks()
    events: list[ChatStreamEvent] = []
    try:
        async for event in runner.stream(_plan(), _run()):
            events.append(event)
    finally:
        unseal_unmanaged_tasks()

    assert [event.type for event in events] == [CHAT_EVENT_STARTED, CHAT_EVENT_FAILED]
    assert events[-1].payload["error_code"] == "AGENT_STREAM_START_FAILED"
    # 认领已释放：不会永久占用实例运行权。
    assert runner._run_registry.active_instances == ()
    # 回合收敛为终态并正常收尾，不停留在非终态。
    assert chat.calls[-1]["status"] == CHAT_MESSAGE_FAILED
    assert chat.calls[-1]["error_code"] == "AGENT_STREAM_START_FAILED"
    assert "执行未能启动" in chat.calls[-1]["content"]


async def test_stream_start_cancellation_is_propagated() -> None:
    runner = _runner()
    entered = asyncio.Event()

    def fake_spawn(instance_id: str, coro: Any) -> asyncio.Task[Any]:
        coro.close()
        entered.set()
        raise asyncio.CancelledError()

    runner._spawn_loop = fake_spawn  # type: ignore[method-assign]
    stream: AsyncIterator[ChatStreamEvent] = runner.stream(_plan(), _run())
    await stream.__anext__()

    with pytest.raises(asyncio.CancelledError):
        await stream.__anext__()
    assert entered.is_set()
    # 取消继续传播，但清理仍有界执行且回合不停留在非终态。
    assert len(runner._chat.calls) == 1
    assert runner._chat.calls[0]["status"] == "CANCELLED"

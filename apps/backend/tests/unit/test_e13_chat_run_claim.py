"""E13-B02 Closure：Chat 内联执行必须持有运行注册表认领。"""

from __future__ import annotations

import asyncio

import pytest

from core.errors import AgentStateInvalid
from core.tasks import BackgroundTaskManager
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.chat.agent_runner import ChatAgentRunner


def _runner(registry: AgentInstanceRunRegistry, manager: BackgroundTaskManager | None = None):
    runner = object.__new__(ChatAgentRunner)
    runner._run_registry = registry
    runner._task_manager = manager
    return runner


async def test_claim_held_while_running_and_released_after_success() -> None:
    registry = AgentInstanceRunRegistry()
    runner = _runner(registry)
    release = asyncio.Event()

    async def body() -> str:
        await release.wait()
        return "done"

    task = runner._spawn_loop("inst-chat", body())
    await asyncio.sleep(0)
    assert registry.is_running("inst-chat")

    release.set()
    assert await task == "done"
    assert not registry.is_running("inst-chat")


async def test_claim_released_after_exception() -> None:
    registry = AgentInstanceRunRegistry()
    runner = _runner(registry)

    async def explode() -> None:
        raise RuntimeError("model failed")

    task = runner._spawn_loop("inst-chat-err", explode())
    with pytest.raises(RuntimeError):
        await task
    assert not registry.is_running("inst-chat-err")


async def test_claim_released_after_cancel() -> None:
    registry = AgentInstanceRunRegistry()
    runner = _runner(registry)

    async def idle() -> None:
        await asyncio.Event().wait()

    task = runner._spawn_loop("inst-chat-cancel", idle())
    await asyncio.sleep(0)
    assert registry.is_running("inst-chat-cancel")

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not registry.is_running("inst-chat-cancel")


async def test_claim_conflict_rejects_second_loop() -> None:
    registry = AgentInstanceRunRegistry()
    runner = _runner(registry)
    holder = registry.try_claim("inst-busy")
    assert holder is not None

    failed = runner._spawn_loop("inst-busy", asyncio.sleep(0))
    with pytest.raises(AgentStateInvalid):
        await failed

    assert registry.is_running("inst-busy")
    registry.release("inst-busy", holder)


async def test_different_instances_run_in_parallel() -> None:
    registry = AgentInstanceRunRegistry()
    runner = _runner(registry)
    release = asyncio.Event()

    async def body() -> None:
        await release.wait()

    first = runner._spawn_loop("inst-a", body())
    second = runner._spawn_loop("inst-b", body())
    await asyncio.sleep(0)
    assert set(registry.active_instances) == {"inst-a", "inst-b"}

    release.set()
    await asyncio.gather(first, second)
    assert registry.active_instances == ()


async def test_task_manager_tracks_chat_loop() -> None:
    registry = AgentInstanceRunRegistry()
    manager = BackgroundTaskManager()
    runner = _runner(registry, manager)
    release = asyncio.Event()

    async def body() -> None:
        await release.wait()

    task = runner._spawn_loop("inst-managed", body())
    assert manager.active_count == 1

    release.set()
    await task
    assert manager.active_count == 0
    assert not registry.is_running("inst-managed")

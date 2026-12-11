"""E13-B02 Closure：运行注册表取消语义与异常路径认领释放。"""

from __future__ import annotations

import asyncio

import pytest

from core.tasks import BackgroundTaskManager
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry


async def test_cancel_timeout_keeps_claim_until_task_exits() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("inst-1")
    assert token is not None
    release = asyncio.Event()

    async def stubborn() -> None:
        while True:
            try:
                await release.wait()
                return
            except asyncio.CancelledError:
                continue

    task = registry.run(instance_id="inst-1", token=token, coro=stubborn())
    await asyncio.sleep(0)

    assert await registry.cancel("inst-1", timeout=0.2) is False
    assert registry.is_running("inst-1")
    assert not task.done()

    release.set()
    await asyncio.wait_for(task, timeout=5)
    assert not registry.is_running("inst-1")


async def test_cancel_returns_true_and_releases_claim() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("inst-2")
    assert token is not None

    async def idle() -> None:
        await asyncio.Event().wait()

    task = registry.run(instance_id="inst-2", token=token, coro=idle())
    await asyncio.sleep(0)

    assert await registry.cancel("inst-2", timeout=2.0) is True
    assert task.done()
    assert not registry.is_running("inst-2")


async def test_closed_task_manager_releases_claim() -> None:
    registry = AgentInstanceRunRegistry()
    manager = BackgroundTaskManager()
    await manager.shutdown()
    token = registry.try_claim("inst-3")
    assert token is not None

    with pytest.raises(RuntimeError):
        registry.run(
            instance_id="inst-3",
            token=token,
            coro=asyncio.sleep(0),
            task_manager=manager,
        )

    assert not registry.is_running("inst-3")
    replacement = registry.try_claim("inst-3")
    assert replacement is not None
    registry.release("inst-3", replacement)

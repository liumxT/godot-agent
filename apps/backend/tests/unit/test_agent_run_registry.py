"""E13-B02 Agent Instance 运行注册表测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from core.tasks import BackgroundTaskManager
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.worker import AgentExecutionRunner


async def test_claim_is_exclusive_and_release_is_token_scoped() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("ins_1")
    assert token is not None
    assert registry.is_running("ins_1")
    assert registry.try_claim("ins_1") is None

    registry.release("ins_1", object())
    assert registry.is_running("ins_1")

    registry.release("ins_1", token)
    assert not registry.is_running("ins_1")
    assert registry.active_instances == ()


async def test_concurrent_claims_yield_single_owner() -> None:
    registry = AgentInstanceRunRegistry()

    async def claim() -> bool:
        await asyncio.sleep(0)
        return registry.try_claim("ins_1") is not None

    results = await asyncio.gather(*(claim() for _ in range(20)))
    assert sum(results) == 1


async def test_different_instances_run_in_parallel() -> None:
    registry = AgentInstanceRunRegistry()
    assert registry.try_claim("ins_1") is not None
    assert registry.try_claim("ins_2") is not None
    assert registry.active_instances == ("ins_1", "ins_2")


async def test_run_releases_on_normal_completion() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("ins_1")

    async def finish() -> str:
        await asyncio.sleep(0)
        return "done"

    task = registry.run(instance_id="ins_1", token=token, coro=finish())
    assert await task == "done"
    await asyncio.sleep(0)
    assert not registry.is_running("ins_1")


async def test_run_releases_on_exception() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("ins_1")

    async def boom() -> None:
        raise RuntimeError("boom")

    task = registry.run(instance_id="ins_1", token=token, coro=boom())
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    assert not registry.is_running("ins_1")


async def test_run_releases_on_cancel() -> None:
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("ins_1")

    async def forever() -> None:
        await asyncio.sleep(3600)

    task = registry.run(instance_id="ins_1", token=token, coro=forever())
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    assert not registry.is_running("ins_1")


async def test_shutdown_releases_registry_entries() -> None:
    manager = BackgroundTaskManager()
    registry = AgentInstanceRunRegistry()
    token = registry.try_claim("ins_1")

    async def forever() -> None:
        await asyncio.sleep(3600)

    registry.run(
        instance_id="ins_1",
        token=token,
        coro=forever(),
        task_manager=manager,
    )
    await asyncio.sleep(0)
    assert registry.active_instances == ("ins_1",)

    await manager.shutdown(timeout=1.0)
    await asyncio.sleep(0)
    assert registry.active_instances == ()
    assert manager.active_count == 0


class _StubLoop:
    def __init__(self) -> None:
        self.runs: list[str] = []

    async def run(self, instance_id: str):
        self.runs.append(instance_id)
        await asyncio.sleep(3600)


class _RepeatScheduler:
    def __init__(self, instance_id: str) -> None:
        self._instance_id = instance_id

    async def claim_next(self):
        return SimpleNamespace(instance_id=self._instance_id)


async def test_worker_does_not_spawn_duplicate_loop_for_same_instance() -> None:
    manager = BackgroundTaskManager()
    registry = AgentInstanceRunRegistry()
    loop = _StubLoop()
    runner = AgentExecutionRunner(
        loop_provider=lambda: loop,
        scheduler=_RepeatScheduler("ins_1"),
        poll_interval=0.01,
        task_manager=manager,
        run_registry=registry,
    )

    runner.start()
    for _ in range(100):
        if loop.runs:
            break
        await asyncio.sleep(0.01)
    # 再给调度器多个轮询周期，若缺少互斥会重复启动。
    await asyncio.sleep(0.1)

    assert loop.runs == ["ins_1"]
    assert registry.active_instances == ("ins_1",)

    await runner.stop(timeout=1.0)
    await asyncio.sleep(0)
    assert registry.active_instances == ()
    assert manager.active_count == 0

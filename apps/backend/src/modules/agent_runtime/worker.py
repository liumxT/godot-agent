"""Agent 执行驱动（修复 E6 假运行）。

把 ``AgentExecutionLoop`` 接入生产执行路径：

- API 层 start/resume 后调用 :func:`run_loop_safe` 创建后台任务执行 Loop，
  而不是只迁移 Instance 状态；
- :class:`AgentExecutionRunner` 作为兜底轮询 worker，认领 READY 实例并执行，
  用于非 API 触发的场景（如恢复后的实例）。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from core.tasks import BackgroundTaskManager, spawn_unmanaged_task
from modules.agent_runtime.loop import AgentExecutionLoop, LoopResult
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.scheduler import AgentScheduler

__all__ = ["AgentExecutionRunner", "run_loop_safe"]

_logger = logging.getLogger(__name__)


async def run_loop_safe(loop: AgentExecutionLoop, instance_id: str) -> LoopResult | None:
    """在后台任务中安全执行 Loop，异常只记录日志，不向调用方传播。"""
    try:
        return await loop.run(instance_id)
    except Exception:
        _logger.exception("Agent execution loop failed for instance %s", instance_id)
        return None


class AgentExecutionRunner:
    """后台轮询 worker：认领 READY 实例并交给 Loop 执行。"""

    def __init__(
        self,
        *,
        loop_provider: Callable[[], AgentExecutionLoop],
        scheduler: AgentScheduler,
        poll_interval: float = 1.0,
        task_manager: BackgroundTaskManager | None = None,
        run_registry: AgentInstanceRunRegistry | None = None,
    ) -> None:
        self._loop_provider = loop_provider
        self._scheduler = scheduler
        self._poll_interval = poll_interval
        self._task_manager = task_manager
        self._run_registry = run_registry
        self._stop = False
        self._task: asyncio.Task[None] | None = None
        self._children: set[asyncio.Task[LoopResult | None]] = set()
        self._stop_timeouts: tuple[str, ...] = ()

    @property
    def stop_timeouts(self) -> tuple[str, ...]:
        """最近一次 stop() 中未在期限内结束的任务名，供关闭报告汇总。"""

        return self._stop_timeouts

    @property
    def has_active_tasks(self) -> bool:
        """轮询任务或任一执行循环仍存活（取消请求不算终止）。"""

        if self._task is not None and not self._task.done():
            return True
        return any(not child.done() for child in self._children)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop = False
        self._task = self._spawn(self.run_forever(), name="agent-execution-runner")

    async def stop(self, *, timeout: float = 5.0) -> None:
        """停止轮询并限时等待所有执行循环结束，避免关闭后继续写库。"""

        self._stop = True
        self._stop_timeouts = ()
        targets = [
            task for task in (self._task, *self._children) if task is not None and not task.done()
        ]
        for task in targets:
            task.cancel()
        if targets:
            done, still = await asyncio.wait(targets, timeout=timeout)
            self._stop_timeouts = tuple(task.get_name() for task in still)
            for task in still:
                _logger.error(
                    "agent task did not stop within %.2fs: %s",
                    timeout,
                    task.get_name(),
                )
                task.cancel()
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            await asyncio.sleep(0)
        # 仍有任务存活时保留引用：关闭门控依赖该引用判定任务尚未终止，
        # 提前清空会让唯一可观测证据丢失。
        if not any(not task.done() for task in targets):
            self._task = None
            self._children.clear()

    def _spawn(self, coro, *, name: str) -> asyncio.Task[Any]:
        if self._task_manager is not None:
            return self._task_manager.create(coro, name=name)
        # 无托管器的 fallback 裸任务必须登记，否则关闭门控无法观测其存活。
        return spawn_unmanaged_task(coro, name=name)

    async def run_forever(self) -> None:
        while not self._stop:
            instance = None
            try:
                instance = await self._scheduler.claim_next()
            except Exception:
                _logger.exception("Agent runner claim_next failed")
            if instance is not None:
                try:
                    child = self._start_child(instance.instance_id)
                except Exception:
                    _logger.exception("Agent runner failed to start loop: %s", instance.instance_id)
                    child = None
                if child is not None:
                    self._children.add(child)
                    child.add_done_callback(self._children.discard)
            await asyncio.sleep(self._poll_interval)

    def _start_child(self, instance_id: str) -> asyncio.Task[Any] | None:
        """认领实例运行权并启动循环；已有循环时跳过。"""

        coro = run_loop_safe(self._loop_provider(), instance_id)
        name = f"agent-loop-{instance_id}"
        if self._run_registry is None:
            return self._spawn(coro, name=name)
        token = self._run_registry.try_claim(instance_id)
        if token is None:
            coro.close()
            return None
        return self._run_registry.run(
            instance_id=instance_id,
            token=token,
            coro=coro,
            task_manager=self._task_manager,
            name=name,
        )

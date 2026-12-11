"""Agent Instance 运行注册表（E13-B02）。

在单进程内保证同一个 Agent Instance 同时最多存在一个执行循环：

- ``try_claim`` / ``release`` 为同步操作，在事件循环线程内不存在检查与占位之间的
  await 窗口，因此不会出现 API 层“先查状态再建任务”的 TOCTOU 竞争；
- 执行任务统一交给 B-01 的 ``BackgroundTaskManager`` 托管，正常结束、异常、
  取消与 Shutdown 都会通过 ``finally`` 释放注册；
- 不同 Instance 使用不同键，可以并行执行。

适用边界：当前产品仅运行一个 Backend 进程（本地 SQLite 单实例部署）。
本注册表不提供跨进程互斥，多进程部署需另行依赖数据库原子认领与部署约束。
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from core.tasks import BackgroundTaskManager, spawn_unmanaged_task

__all__ = ["AgentInstanceRunRegistry"]


class AgentInstanceRunRegistry:
    """进程内 Agent Instance 运行注册表。"""

    def __init__(self) -> None:
        self._tokens: dict[str, object] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    def try_claim(self, instance_id: str) -> object | None:
        """尝试认领运行权；已被占用时返回 None。调用方不得在检查前 await。"""

        if instance_id in self._tokens:
            return None
        token = object()
        self._tokens[instance_id] = token
        return token

    def release(self, instance_id: str, token: object) -> None:
        """仅释放持有者自己的认领，避免旧任务清理新任务的注册。"""

        if self._tokens.get(instance_id) is token:
            del self._tokens[instance_id]
            self._tasks.pop(instance_id, None)

    def is_running(self, instance_id: str) -> bool:
        return instance_id in self._tokens

    @property
    def active_instances(self) -> tuple[str, ...]:
        """当前持有运行权的实例（供测试与诊断）。"""

        return tuple(sorted(self._tokens))

    def run(
        self,
        *,
        instance_id: str,
        token: object,
        coro: Coroutine[Any, Any, Any],
        task_manager: BackgroundTaskManager | None = None,
        name: str | None = None,
    ) -> asyncio.Task[Any]:
        """以受管任务启动执行循环，并在结束时释放认领。"""

        task_name = name or f"agent-loop-{instance_id}"
        wrapped = self._wrap(instance_id, token, coro)
        try:
            if task_manager is not None:
                task = task_manager.create(wrapped, name=task_name)
            else:
                # 无托管器的 fallback 同样登记裸任务：Dispose 期间拒绝创建，
                # 完成前保持引用，关闭门控可识别仍存活任务。
                task = spawn_unmanaged_task(wrapped, name=task_name)
        except BaseException:
            wrapped.close()
            coro.close()
            self.release(instance_id, token)
            raise
        self._tasks[instance_id] = task
        return task

    async def cancel(self, instance_id: str, *, timeout: float = 2.0) -> bool:
        """取消实例当前执行循环并限时等待；未退出时保持认领，由任务自身释放。"""

        task = self._tasks.get(instance_id)
        if task is None or task.done():
            return False
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            # 超时不反复 cancel，避免打断任务 finally 中的清理；认领继续由该任务持有。
            return False
        await asyncio.gather(*done, return_exceptions=True)
        return True

    async def _wrap(
        self,
        instance_id: str,
        token: object,
        coro: Coroutine[Any, Any, Any],
    ) -> Any:
        try:
            return await coro
        finally:
            self.release(instance_id, token)

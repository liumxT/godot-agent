"""受管后台任务管理器（E13-B01）。

统一登记后台 ``asyncio.Task``，解决任务未托管、未取消、未观测的问题：

- 保存引用，避免任务被垃圾回收；
- 完成回调中记录异常，供诊断与测试观测；
- 关闭时取消全部任务并限时等待，超时记录失败后强制推进，
  防止数据库释放后仍有任务继续访问连接。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from enum import Enum
from typing import Any

from core.logging import get_logger

__all__ = [
    "BackgroundTaskFailure",
    "BackgroundTaskManager",
    "TaskState",
    "UnmanagedTaskTracker",
    "seal_unmanaged_tasks",
    "spawn_unmanaged_task",
    "track_unmanaged_task",
    "unmanaged_task_names",
    "unseal_unmanaged_tasks",
]


class TaskState(str, Enum):
    """单引用后台任务的可观测状态。

    ``NOT_STARTED`` / ``STOPPED`` 表示确认没有存活任务；``RUNNING`` 表示任务
    仍存活（是否已请求取消不影响判定）；``LOST`` 表示任务启动过但唯一引用
    已丢失，状态不可判定，调用方必须按未知处理。
    """

    NOT_STARTED = "NOT_STARTED"
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"
    LOST = "LOST"


class UnmanagedTaskTracker:
    """未纳入 ``BackgroundTaskManager`` 的裸任务登记器（E13-B03-03-2）。

    SSE pump 与 Worker fallback 等裸任务没有统一托管器，只靠局部变量持有引用
    时一旦引用丢失就无法判断是否仍有数据库访问。此登记器在任务完成前持续持有
    引用，完成回调中才移除，避免提前清除唯一可观测引用。
    """

    def __init__(self) -> None:
        self._tasks: dict[asyncio.Task[Any], str] = {}
        self._sealed = False

    @property
    def sealed(self) -> bool:
        return self._sealed

    def seal(self) -> None:
        """关闭入口：阻止关闭门控与 Dispose 之间再创建裸任务。"""

        self._sealed = True

    def unseal(self) -> None:
        self._sealed = False

    def track(self, task: asyncio.Task[Any], *, name: str) -> asyncio.Task[Any]:
        if task.done():
            return task
        self._tasks[task] = name
        task.add_done_callback(self._tasks.pop)
        return task

    @property
    def active_names(self) -> tuple[str, ...]:
        """仍存活的裸任务名；已关闭事件循环上的残留任务不参与判定。"""

        active = [
            name
            for task, name in self._tasks.items()
            if not task.done() and not task.get_loop().is_closed()
        ]
        return tuple(sorted(active))

    @property
    def active_count(self) -> int:
        return len(self.active_names)


_UNMANAGED = UnmanagedTaskTracker()


def track_unmanaged_task(task: asyncio.Task[Any], *, name: str) -> asyncio.Task[Any]:
    return _UNMANAGED.track(task, name=name)


def spawn_unmanaged_task(coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
    """创建并登记裸任务；关闭门控期间拒绝创建，避免 Dispose 后写库。"""

    if _UNMANAGED.sealed:
        coro.close()
        raise RuntimeError(f"关闭进行中，拒绝创建后台任务: {name}")
    return _UNMANAGED.track(asyncio.create_task(coro, name=name), name=name)


def unmanaged_task_names() -> tuple[str, ...]:
    return _UNMANAGED.active_names


def seal_unmanaged_tasks() -> None:
    _UNMANAGED.seal()


def unseal_unmanaged_tasks() -> None:
    _UNMANAGED.unseal()


@dataclass(frozen=True)
class BackgroundTaskFailure:
    """后台任务失败记录。"""

    name: str
    error_type: str
    message: str


class BackgroundTaskManager:
    """轻量后台任务托管器，不引入第三方依赖。"""

    def __init__(
        self,
        *,
        logger: logging.Logger | None = None,
        shutdown_timeout: float = 5.0,
    ) -> None:
        self._logger = logger or get_logger("backend.tasks")
        self._shutdown_timeout = shutdown_timeout
        self._tasks: dict[asyncio.Task[Any], str] = {}
        self._failures: list[BackgroundTaskFailure] = []
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def active_count(self) -> int:
        """仍在运行（未完成）的受管任务数。"""

        return sum(1 for task in self._tasks if not task.done())

    @property
    def active_task_names(self) -> tuple[str, ...]:
        """仍在运行（未完成）的受管任务名，供关闭门控记录阻断来源。"""

        return tuple(sorted(name for task, name in self._tasks.items() if not task.done()))

    @property
    def failures(self) -> tuple[BackgroundTaskFailure, ...]:
        """已观测到的任务失败（最多保留最近 50 条）。"""

        return tuple(self._failures)

    def create(self, coro: Coroutine[Any, Any, Any], *, name: str) -> asyncio.Task[Any]:
        """登记并启动后台任务；关闭后拒绝创建，避免写入已释放资源。"""

        if self._closed:
            coro.close()
            raise RuntimeError(f"后台任务管理器已关闭，拒绝创建任务: {name}")
        task = asyncio.create_task(coro, name=name)
        self._tasks[task] = name
        task.add_done_callback(self._on_done)
        return task

    def _on_done(self, task: asyncio.Task[Any]) -> None:
        name = self._tasks.pop(task, task.get_name())
        if task.cancelled():
            self._logger.debug("background task cancelled: %s", name)
            return
        error = task.exception()
        if error is None:
            return
        failure = BackgroundTaskFailure(name, type(error).__name__, str(error))
        self._failures.append(failure)
        if len(self._failures) > 50:
            del self._failures[0]
        self._logger.error(
            "background task failed: %s (%s)",
            name,
            failure.error_type,
            exc_info=error,
        )

    async def shutdown(self, *, timeout: float | None = None) -> None:
        """取消并等待全部受管任务；超时不无限等待，记录后继续关闭流程。"""

        self._closed = True
        pending = [task for task in self._tasks if not task.done()]
        for task in pending:
            task.cancel()
        if not pending:
            return

        limit = self._shutdown_timeout if timeout is None else timeout
        done, still = await asyncio.wait(pending, timeout=limit)
        for task in still:
            name = self._tasks.get(task, task.get_name())
            self._failures.append(BackgroundTaskFailure(name, "TimeoutError", f"{limit}s 内未结束"))
            self._logger.error(
                "background task did not stop within %.2fs: %s",
                limit,
                name,
            )
            task.cancel()
        if done:
            await asyncio.gather(*done, return_exceptions=True)
        # 让完成回调先执行，调用方随后观察 active_count 与 failures。
        await asyncio.sleep(0)

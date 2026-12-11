"""对话过期清理（P2）。

保留期默认 7 天，可通过配置调整；清理按 ``expires_at <= now`` 删除会话并级联
删除消息。后台任务仅在非测试环境启动，测试直接调用 :meth:`purge_expired`。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from core.security.tokens import utcnow
from core.tasks import TaskState
from infrastructure.database.service import DatabaseService
from infrastructure.database.transaction import transaction
from modules.chat.repository import ChatSessionRepository

logger = logging.getLogger(__name__)


class ChatRetentionService:
    def __init__(
        self, database: DatabaseService, *, retention_days: int = 7, clock: Any = utcnow
    ) -> None:
        self._database = database
        self._retention_days = retention_days
        self._clock = clock

    @property
    def retention_days(self) -> int:
        return self._retention_days

    async def purge_expired(self) -> int:
        now = self._clock()
        async with self._database.session() as session, transaction(session):
            repository = ChatSessionRepository(session)
            due = await repository.list_due(now)
            return await repository.delete_due(due)

    async def count_due(self) -> int:
        now = self._clock()
        async with self._database.session() as session:
            repository = ChatSessionRepository(session)
            due = await repository.list_due(now)
        return len(due)


class ChatRetentionTask:
    def __init__(self, service: ChatRetentionService, *, interval_seconds: int = 3600) -> None:
        self._service = service
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()
        self._started = False

    @property
    def task_state(self) -> TaskState:
        """存活状态；启动过但引用丢失时必须视为不可判定。"""

        if self._task is not None:
            return TaskState.STOPPED if self._task.done() else TaskState.RUNNING
        return TaskState.LOST if self._started else TaskState.NOT_STARTED

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._loop(), name="chat-retention")
        self._started = True

    async def stop(self) -> None:
        self._stopped.set()
        task = self._task
        if task is None:
            self._started = False
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            # 只有任务确实终止后才清除唯一可观测引用；stop 自身被取消时保留引用，
            # 让关闭门控继续看到 RUNNING 而不是误判为已终止。
            if task.done():
                self._task = None
                self._started = False

    async def run_once(self) -> int:
        return await self._service.purge_expired()

    async def _loop(self) -> None:
        while not self._stopped.is_set():
            try:
                purged = await self._service.purge_expired()
                if purged:
                    logger.info("对话过期清理完成: 删除 %s 个会话", purged)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("对话过期清理失败")
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=self._interval)
            except TimeoutError:
                continue

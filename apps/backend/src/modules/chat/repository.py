"""对话域仓储（P2）。

只接收 SQLAlchemy Session，不创建引擎、不提交事务；事务边界由 Service 控制。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select

from infrastructure.database.repository import BaseRepository
from modules.chat.models import (
    CHAT_MESSAGE_COMPLETED,
    CHAT_ROLE_ASSISTANT,
    CHAT_ROLE_USER,
    ChatAgentRunModel,
    ChatMessageModel,
    ChatSessionModel,
)


class ChatSessionRepository(BaseRepository[ChatSessionModel]):
    model = ChatSessionModel

    async def list_for_project(
        self,
        project_id: str,
        *,
        client_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ChatSessionModel], int]:
        conditions = [ChatSessionModel.project_id == project_id]
        if client_id is not None:
            conditions.append(ChatSessionModel.client_id == client_id)
        if status is not None:
            conditions.append(ChatSessionModel.status == status)
        total = await self.session.scalar(
            select(func.count()).select_from(ChatSessionModel).where(*conditions)
        )
        rows = await self.session.scalars(
            select(ChatSessionModel)
            .where(*conditions)
            .order_by(ChatSessionModel.updated_at.desc(), ChatSessionModel.session_id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows), int(total or 0)

    async def list_due(self, now: datetime) -> list[str]:
        rows = await self.session.scalars(
            select(ChatSessionModel.session_id).where(ChatSessionModel.expires_at <= now)
        )
        return list(rows)

    async def delete_due(self, session_ids: list[str]) -> int:
        if not session_ids:
            return 0
        await self.session.execute(
            delete(ChatMessageModel).where(ChatMessageModel.session_id.in_(session_ids))
        )
        result = await self.session.execute(
            delete(ChatSessionModel).where(ChatSessionModel.session_id.in_(session_ids))
        )
        return int(result.rowcount or 0)


class ChatMessageRepository(BaseRepository[ChatMessageModel]):
    model = ChatMessageModel

    async def list_for_session(
        self, session_id: str, *, limit: int = 100, offset: int = 0
    ) -> tuple[list[ChatMessageModel], int]:
        total = await self.session.scalar(
            select(func.count())
            .select_from(ChatMessageModel)
            .where(ChatMessageModel.session_id == session_id)
        )
        rows = await self.session.scalars(
            select(ChatMessageModel)
            .where(ChatMessageModel.session_id == session_id)
            .order_by(ChatMessageModel.sequence, ChatMessageModel.created_at)
            .limit(limit)
            .offset(offset)
        )
        return list(rows), int(total or 0)

    async def latest_sequence(self, session_id: str) -> int:
        value = await self.session.scalar(
            select(func.max(ChatMessageModel.sequence)).where(
                ChatMessageModel.session_id == session_id
            )
        )
        return int(value or 0)

    async def count_for_session(self, session_id: str) -> int:
        value = await self.session.scalar(
            select(func.count())
            .select_from(ChatMessageModel)
            .where(ChatMessageModel.session_id == session_id)
        )
        return int(value or 0)

    async def get_by_client_message_id(
        self, session_id: str, client_message_id: str
    ) -> ChatMessageModel | None:
        return await self.session.scalar(
            select(ChatMessageModel).where(
                ChatMessageModel.session_id == session_id,
                ChatMessageModel.client_message_id == client_message_id,
            )
        )

    async def get_by_turn(self, session_id: str, turn_id: str) -> ChatMessageModel | None:
        return await self.session.scalar(
            select(ChatMessageModel).where(
                ChatMessageModel.session_id == session_id,
                ChatMessageModel.turn_id == turn_id,
                ChatMessageModel.role == CHAT_ROLE_ASSISTANT,
            )
        )

    async def list_completed_history(
        self, session_id: str, *, limit: int
    ) -> list[ChatMessageModel]:
        """按时间正序返回最近 ``limit`` 条已完成对话消息（user / assistant）。"""

        rows = await self.session.scalars(
            select(ChatMessageModel)
            .where(
                ChatMessageModel.session_id == session_id,
                ChatMessageModel.status == CHAT_MESSAGE_COMPLETED,
                ChatMessageModel.role.in_((CHAT_ROLE_USER, CHAT_ROLE_ASSISTANT)),
            )
            .order_by(ChatMessageModel.sequence.desc())
            .limit(limit)
        )
        return list(reversed(list(rows)))

    async def delete_for_session(self, session_id: str) -> int:
        result = await self.session.execute(
            delete(ChatMessageModel).where(ChatMessageModel.session_id == session_id)
        )
        return int(result.rowcount or 0)


class ChatAgentRunRepository(BaseRepository[ChatAgentRunModel]):
    model = ChatAgentRunModel

    async def latest_for_session(self, session_id: str) -> ChatAgentRunModel | None:
        return await self.session.scalar(
            select(ChatAgentRunModel)
            .where(ChatAgentRunModel.session_id == session_id)
            .order_by(ChatAgentRunModel.created_at.desc(), ChatAgentRunModel.run_id.desc())
            .limit(1)
        )

    async def list_for_session(self, session_id: str) -> list[ChatAgentRunModel]:
        rows = await self.session.scalars(
            select(ChatAgentRunModel)
            .where(ChatAgentRunModel.session_id == session_id)
            .order_by(ChatAgentRunModel.created_at, ChatAgentRunModel.run_id)
        )
        return list(rows)

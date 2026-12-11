"""对话域实体（P2）。

会话按 ``project_id + client_id`` 隔离；消息保存角色、内容、状态、引用文件、
工具调用摘要与 token 用量。会话超过保留期由清理任务删除（级联删除消息）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from infrastructure.database.base import Base

CHAT_SESSION_ACTIVE = "ACTIVE"
CHAT_SESSION_ARCHIVED = "ARCHIVED"
CHAT_SESSION_EXPIRED = "EXPIRED"
CHAT_SESSION_STATUSES = frozenset(
    {CHAT_SESSION_ACTIVE, CHAT_SESSION_ARCHIVED, CHAT_SESSION_EXPIRED}
)

CHAT_ROLE_USER = "user"
CHAT_ROLE_ASSISTANT = "assistant"
CHAT_ROLE_SYSTEM = "system"
CHAT_ROLE_TOOL = "tool"
CHAT_ROLES = frozenset({CHAT_ROLE_USER, CHAT_ROLE_ASSISTANT, CHAT_ROLE_SYSTEM, CHAT_ROLE_TOOL})

CHAT_MESSAGE_PENDING = "PENDING"
CHAT_MESSAGE_STREAMING = "STREAMING"
CHAT_MESSAGE_COMPLETED = "COMPLETED"
CHAT_MESSAGE_FAILED = "FAILED"
CHAT_MESSAGE_CANCELLED = "CANCELLED"
CHAT_MESSAGE_STATUSES = frozenset(
    {
        CHAT_MESSAGE_PENDING,
        CHAT_MESSAGE_STREAMING,
        CHAT_MESSAGE_COMPLETED,
        CHAT_MESSAGE_FAILED,
        CHAT_MESSAGE_CANCELLED,
    }
)


class ChatSessionModel(Base):
    __tablename__ = "chat_sessions"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    client_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("e2_clients.client_id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=CHAT_SESSION_ACTIVE)
    model_key: Mapped[str] = mapped_column(String(128), nullable=False)
    message_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    active_turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_chat_sessions_project", "project_id", "created_at"),
        Index("ix_chat_sessions_client", "client_id", "updated_at"),
        Index("ix_chat_sessions_status", "status"),
    )


class ChatAgentRunModel(Base):
    """聊天会话与 Agent 实例的持久化映射（P7）。

    进程重启后仍能按会话找回最近的 Agent 实例与预算快照，
    避免断线恢复与执行轨迹只依赖进程内状态。
    """

    __tablename__ = "chat_agent_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("chat_sessions.session_id", ondelete="CASCADE"), nullable=False
    )
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    attempt_id: Mapped[str] = mapped_column(String(64), nullable=False)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_cost: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("session_id", "instance_id", name="uq_chat_agent_runs_session_instance"),
        Index("ix_chat_agent_runs_session", "session_id", "created_at"),
    )


class ChatMessageModel(Base):
    __tablename__ = "chat_messages"

    message_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("chat_sessions.session_id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default=CHAT_MESSAGE_COMPLETED)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    turn_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    client_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    referenced_files_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    tool_calls_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    usage_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("session_id", "client_message_id", name="uq_chat_messages_client_message"),
        Index("ix_chat_messages_session_created", "session_id", "created_at"),
        Index("ix_chat_messages_session_sequence", "session_id", "sequence"),
        Index("ix_chat_messages_turn", "turn_id"),
    )

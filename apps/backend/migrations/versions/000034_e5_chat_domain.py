"""E5-P2：对话域表（会话、消息）。

Revision ID: 000034
Revises: 000033
Create Date: 2026-12-01

约束：
- 会话按项目与客户端隔离，超过保留期由清理任务删除（级联消息）；
- 消息按 ``session_id + sequence`` 排序，索引覆盖 ``session_id + created_at``；
- ``(session_id, client_message_id)`` 唯一，用于重复发送的幂等返回。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "000034"
down_revision: str | None = "000033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("client_id", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("model_key", sa.String(length=128), nullable=False),
        sa.Column("message_count", sa.Integer(), nullable=False),
        sa.Column("active_turn_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["projects.project_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["client_id"], ["e2_clients.client_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index("ix_chat_sessions_project", "chat_sessions", ["project_id", "created_at"])
    op.create_index("ix_chat_sessions_client", "chat_sessions", ["client_id", "updated_at"])
    op.create_index("ix_chat_sessions_status", "chat_sessions", ["status"])

    op.create_table(
        "chat_messages",
        sa.Column("message_id", sa.String(length=64), nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=16), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("turn_id", sa.String(length=64), nullable=True),
        sa.Column("client_message_id", sa.String(length=128), nullable=True),
        sa.Column("referenced_files_json", sa.Text(), nullable=False),
        sa.Column("tool_calls_json", sa.Text(), nullable=True),
        sa.Column("usage_json", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["chat_sessions.session_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("message_id"),
        sa.UniqueConstraint(
            "session_id", "client_message_id", name="uq_chat_messages_client_message"
        ),
    )
    op.create_index(
        "ix_chat_messages_session_created", "chat_messages", ["session_id", "created_at"]
    )
    op.create_index(
        "ix_chat_messages_session_sequence", "chat_messages", ["session_id", "sequence"]
    )
    op.create_index("ix_chat_messages_turn", "chat_messages", ["turn_id"])


def downgrade() -> None:
    op.drop_index("ix_chat_messages_turn", table_name="chat_messages")
    op.drop_index("ix_chat_messages_session_sequence", table_name="chat_messages")
    op.drop_index("ix_chat_messages_session_created", table_name="chat_messages")
    op.drop_table("chat_messages")
    op.drop_index("ix_chat_sessions_status", table_name="chat_sessions")
    op.drop_index("ix_chat_sessions_client", table_name="chat_sessions")
    op.drop_index("ix_chat_sessions_project", table_name="chat_sessions")
    op.drop_table("chat_sessions")

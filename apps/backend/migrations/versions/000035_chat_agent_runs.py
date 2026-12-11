"""P7：聊天会话与 Agent 实例的持久化映射。

Revision ID: 000035
Revises: 000034
Create Date: 2026-12-01

约束：
- ``chat_agent_runs`` 记录会话内每次 Agent 执行对应的实例与预算快照；
- 会话删除时级联删除映射，避免孤儿记录；
- ``(session_id, instance_id)`` 唯一，重复写入不产生重复轨迹。
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "000035"
down_revision: str | None = "000034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chat_agent_runs",
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("instance_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("attempt_id", sa.String(length=64), nullable=False),
        sa.Column("max_tokens", sa.Integer(), nullable=True),
        sa.Column("max_cost", sa.Float(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["chat_sessions.session_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id"),
        sa.UniqueConstraint(
            "session_id", "instance_id", name="uq_chat_agent_runs_session_instance"
        ),
    )
    op.create_index("ix_chat_agent_runs_session", "chat_agent_runs", ["session_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_chat_agent_runs_session", table_name="chat_agent_runs")
    op.drop_table("chat_agent_runs")

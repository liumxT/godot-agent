"""对话流式事件（P2）。

事件结构与 P0 冻结契约 ``chat/stream-event.schema.json`` 对齐：
``protocol_version``、``event_id``、``session_id``、``message_id``、``sequence``、
``type``、``timestamp``、``payload``。序列在每个流内从 0 单调递增。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

PROTOCOL_VERSION = "1.0"

CHAT_EVENT_STARTED = "chat.started"
CHAT_EVENT_DELTA = "chat.delta"
CHAT_EVENT_TOOL_CALL = "chat.tool_call"
CHAT_EVENT_APPROVAL_REQUIRED = "chat.approval_required"
CHAT_EVENT_USAGE = "chat.usage"
CHAT_EVENT_COMPLETED = "chat.completed"
CHAT_EVENT_FAILED = "chat.failed"
CHAT_EVENT_CANCELLED = "chat.cancelled"

CHAT_EVENT_TYPES = frozenset(
    {
        CHAT_EVENT_STARTED,
        CHAT_EVENT_DELTA,
        CHAT_EVENT_TOOL_CALL,
        CHAT_EVENT_APPROVAL_REQUIRED,
        CHAT_EVENT_USAGE,
        CHAT_EVENT_COMPLETED,
        CHAT_EVENT_FAILED,
        CHAT_EVENT_CANCELLED,
    }
)

TERMINAL_EVENT_TYPES = frozenset({CHAT_EVENT_COMPLETED, CHAT_EVENT_FAILED, CHAT_EVENT_CANCELLED})


@dataclass(frozen=True, slots=True)
class ChatStreamEvent:
    event_id: str
    session_id: str
    message_id: str | None
    sequence: int
    type: str
    timestamp: str
    payload: dict[str, Any]
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": self.protocol_version,
            "event_id": self.event_id,
            "session_id": self.session_id,
            "message_id": self.message_id,
            "sequence": self.sequence,
            "type": self.type,
            "timestamp": self.timestamp,
            "payload": self.payload,
        }

    def to_sse(self) -> str:
        data = json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))
        return f"event: {self.type}\ndata: {data}\n\n"


def new_event_id() -> str:
    return "evt_" + uuid4().hex[:16]


def make_event(
    *,
    session_id: str,
    message_id: str | None,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    timestamp: datetime,
) -> ChatStreamEvent:
    if event_type not in CHAT_EVENT_TYPES:
        raise ValueError(f"未知对话事件类型: {event_type}")
    return ChatStreamEvent(
        event_id=new_event_id(),
        session_id=session_id,
        message_id=message_id,
        sequence=sequence,
        type=event_type,
        timestamp=timestamp.isoformat(),
        payload=payload,
    )

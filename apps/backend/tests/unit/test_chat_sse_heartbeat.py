"""SSE 心跳：Agent 长等待期间必须持续发送保活注释，避免客户端空闲超时断流。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from app.api import chat as chat_api


class _FakeEvent:
    def __init__(self, name: str) -> None:
        self._name = name

    def to_sse(self) -> str:
        return f"event: {self._name}\n\n"


class _SlowRunner:
    def __init__(self, delay: float) -> None:
        self.delay = delay

    async def stream(self, plan, run) -> AsyncIterator[object]:
        await asyncio.sleep(self.delay)
        yield _FakeEvent("chat.completed")


class _FailingRunner:
    async def stream(self, plan, run) -> AsyncIterator[object]:
        yield _FakeEvent("chat.started")
        raise RuntimeError("boom")


async def test_stream_emits_heartbeat_while_waiting(monkeypatch) -> None:
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 0.01)
    chunks = [
        chunk async for chunk in chat_api._with_heartbeat(_SlowRunner(0.05).stream(None, None))
    ]
    assert ": keep-alive\n\n" in chunks
    assert any("chat.completed" in chunk for chunk in chunks)


async def test_stream_propagates_runner_error(monkeypatch) -> None:
    monkeypatch.setattr(chat_api, "SSE_HEARTBEAT_SECONDS", 5.0)
    chunks: list[str] = []
    with pytest.raises(RuntimeError):
        async for chunk in chat_api._with_heartbeat(_FailingRunner().stream(None, None)):
            chunks.append(chunk)
    assert chunks == ["event: chat.started\n\n"]

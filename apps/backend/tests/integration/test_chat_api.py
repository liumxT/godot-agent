"""E5-P2 对话域测试：SSE 事件顺序、历史分页、断线重连、幂等、取消、过期清理。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from bootstrap.application import create_app
from config.settings import load_settings
from core.errors import NotFoundError, ValidationFailed
from core.security.tokens import utcnow
from infrastructure.database.transaction import transaction
from infrastructure.security.bootstrap import BootstrapTokenStore
from modules.chat.models import (
    CHAT_MESSAGE_CANCELLED,
    CHAT_MESSAGE_COMPLETED,
    CHAT_SESSION_ACTIVE,
    ChatSessionModel,
)
from modules.chat.service import ChatService
from modules.chat.streaming import (
    CHAT_EVENT_CANCELLED,
    CHAT_EVENT_COMPLETED,
    CHAT_EVENT_DELTA,
    CHAT_EVENT_STARTED,
    CHAT_EVENT_USAGE,
)
from modules.model_gateway.registry import CapabilitySetting, ModelRegistryService
from modules.model_gateway.schemas import (
    STREAM_COMPLETED,
    STREAM_CONTENT_DELTA,
    STREAM_STARTED,
    STREAM_USAGE_UPDATE,
    ModelUsage,
    StreamEvent,
)

MODEL_KEY = "chat-test-model"
MODEL_CAPABILITIES = ("TEXT_INPUT", "TEXT_OUTPUT")


class FakeGateway:
    """确定性网关桩：按给定分片产出流式事件。"""

    def __init__(self, chunks: tuple[str, ...]) -> None:
        self.chunks = chunks
        self.requests: list[object] = []

    async def stream(self, request) -> AsyncIterator[StreamEvent]:
        self.requests.append(request)
        yield StreamEvent(type=STREAM_STARTED, request_id="req_chat")
        for chunk in self.chunks:
            yield StreamEvent(type=STREAM_CONTENT_DELTA, request_id="req_chat", content_delta=chunk)
        usage = ModelUsage(input_tokens=3, output_tokens=5, total_tokens=8)
        yield StreamEvent(type=STREAM_USAGE_UPDATE, request_id="req_chat", usage=usage)
        yield StreamEvent(
            type=STREAM_COMPLETED, request_id="req_chat", usage=usage, finish_reason="STOP"
        )


class BlockingGateway:
    """在首个分片后挂起，用于验证取消。"""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(type=STREAM_STARTED, request_id="req_block")
        yield StreamEvent(type=STREAM_CONTENT_DELTA, request_id="req_block", content_delta="部分")
        self.started.set()
        await self.release.wait()
        yield StreamEvent(type=STREAM_COMPLETED, request_id="req_block")


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'chat.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
        chat_max_messages_per_session=20,
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _proof(secret: str, challenge_id: str, challenge: str) -> str:
    digest = hmac.new(
        secret.encode(), f"{challenge_id}.{challenge}".encode(), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


async def _session_for(app, client) -> str:
    bootstrap = app.state.services.get("bootstrap_token", BootstrapTokenStore).token
    registered = await client.post(
        "/api/v1/clients",
        json={"client_type": "admin", "client_name": "chat admin"},
        headers={"X-Bootstrap-Token": bootstrap},
    )
    body = registered.json()
    challenge = (
        await client.post("/api/v1/auth/challenge", json={"client_id": body["client_id"]})
    ).json()
    verified = await client.post(
        "/api/v1/auth/verify",
        json={
            "challenge_id": challenge["challenge_id"],
            "client_id": body["client_id"],
            "proof": _proof(
                body["client_secret"], challenge["challenge_id"], challenge["challenge"]
            ),
        },
    )
    issued = await client.post("/api/v1/sessions", headers=_bearer(verified.json()["access_token"]))
    return issued.json()["session_token"]


async def _register_model(app) -> None:
    registry = app.state.services.get("model_registry_service", ModelRegistryService)
    provider = await registry.register_provider(name="chat-provider", provider_type="OPENAI")
    await registry.register_model(
        provider_id=provider.provider_id,
        model_key=MODEL_KEY,
        display_name="Chat Test Model",
        context_window=16000,
        max_output_tokens=1024,
        capabilities={
            name: CapabilitySetting(support_status="SUPPORTED", evidence_source="test-fixture")
            for name in MODEL_CAPABILITIES
        },
        input_price="0.5",
        output_price="1.5",
        currency="USD",
    )


async def _create_project(client, headers, tmp_path: Path) -> str:
    root = tmp_path / "chat_project"
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    created = await client.post(
        "/api/v1/projects",
        json={"project_root": str(root), "name": "Chat Project"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["project_id"]


async def _create_session(client, headers, project_id: str) -> str:
    created = await client.post(
        "/api/v1/chat/sessions",
        json={"project_id": project_id, "model": MODEL_KEY, "title": "session"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["status"] == CHAT_SESSION_ACTIVE
    assert body["model"] == MODEL_KEY
    return body["session_id"]


def _parse_sse(text: str) -> list[dict]:
    events: list[dict] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
    return events


async def test_sse_event_order_and_history(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        chat._gateway = FakeGateway(("你好", "，世界"))

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)

        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"content": "写一句问候", "client_message_id": "cm-1"},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")

        events = _parse_sse(response.text)
        types = [item["type"] for item in events]
        assert types[0] == CHAT_EVENT_STARTED
        assert types[-1] == CHAT_EVENT_COMPLETED
        assert CHAT_EVENT_DELTA in types
        assert CHAT_EVENT_USAGE in types
        assert all(item["protocol_version"] == "1.0" for item in events)
        assert all(item["session_id"] == session_id for item in events)
        assert [item["sequence"] for item in events] == list(range(len(events)))
        deltas = "".join(
            item["payload"]["delta"] for item in events if item["type"] == CHAT_EVENT_DELTA
        )
        assert deltas == "你好，世界"

        usage = next(item for item in events if item["type"] == CHAT_EVENT_USAGE)["payload"]
        assert usage["input_tokens"] == 3
        assert usage["output_tokens"] == 5
        assert usage["total_tokens"] == 8

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assert history.status_code == 200, history.text
        payload = history.json()
        assert payload["total"] == 2
        roles = [item["role"] for item in payload["items"]]
        assert roles == ["user", "assistant"]
        assistant = payload["items"][1]
        assert assistant["status"] == CHAT_MESSAGE_COMPLETED
        assert assistant["content"] == "你好，世界"
        assert assistant["usage"]["total_tokens"] == 8
        assert assistant["usage"]["estimated_cost"] >= 0


async def test_idempotent_duplicate_returns_same_turn(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        chat._gateway = FakeGateway(("回复",))

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)

        body = {"content": "重复问题", "client_message_id": "dup-1"}
        first = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages", json=body, headers=headers
        )
        second = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages", json=body, headers=headers
        )
        assert first.status_code == 200
        assert second.status_code == 200
        replay = _parse_sse(second.text)
        assert replay[0]["type"] == CHAT_EVENT_STARTED
        assert replay[-1]["type"] == CHAT_EVENT_COMPLETED

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assert history.json()["total"] == 2


async def test_history_pagination(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        chat._gateway = FakeGateway(("答",))

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)
        await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"content": "问题"},
            headers=headers,
        )

        page = await client.get(
            f"/api/v1/chat/sessions/{session_id}/messages?limit=1&offset=1",
            headers=headers,
        )
        assert page.status_code == 200, page.text
        payload = page.json()
        assert payload["total"] == 2
        assert len(payload["items"]) == 1
        assert payload["items"][0]["role"] == "assistant"
        assert payload["limit"] == 1 and payload["offset"] == 1


async def test_concurrent_turn_conflict(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        gateway = BlockingGateway()
        chat._gateway = gateway

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)

        plan = await chat.begin_turn(
            session_id, project_id=project_id, client_id=None, content="第一次"
        )
        consumer = asyncio.create_task(_consume(chat, plan))
        await gateway.started.wait()

        conflict = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"content": "并行第二次"},
            headers=headers,
        )
        assert conflict.status_code == 409, conflict.text

        cancel = await client.post(f"/api/v1/chat/sessions/{session_id}/cancel", headers=headers)
        assert cancel.status_code == 200, cancel.text
        assert cancel.json()["cancelled"] is True

        events = await consumer
        assert events[-1].type == CHAT_EVENT_CANCELLED
        messages, _ = await chat.list_messages(session_id)
        assistant = messages[-1]
        assert assistant.status == CHAT_MESSAGE_CANCELLED
        assert assistant.content == "部分"


async def _consume(chat: ChatService, plan) -> list:
    return [event async for event in chat.stream_plan(plan)]


async def test_message_limit_enforced(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        chat._gateway = FakeGateway(("答",))
        chat._max_messages = 2

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)

        first = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"content": "第一条"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        with pytest.raises(ValidationFailed):
            await chat.begin_turn(
                session_id, project_id=project_id, client_id=None, content="第二条"
            )


async def test_retention_purge_removes_expired(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        retention = app.state.services.get("chat_retention_service")
        database = app.state.services.get("database")

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)

        async with database.session() as session, transaction(session):
            entity = await session.get(ChatSessionModel, session_id)
            entity.expires_at = utcnow() - timedelta(seconds=1)

        purged = await retention.purge_expired()
        assert purged >= 1
        with pytest.raises(NotFoundError):
            await chat.get_session(session_id)


def test_openapi_contains_chat_paths(tmp_path: Path) -> None:
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'openapi.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    paths = app.openapi()["paths"]
    assert "/api/v1/chat/sessions" in paths
    assert "/api/v1/chat/sessions/{session_id}/messages" in paths
    assert "/api/v1/chat/sessions/{session_id}/cancel" in paths
    assert "/api/v1/chat/sessions/{session_id}" in paths


async def test_expired_session_rejects_new_turn(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        chat = app.state.services.get("chat_service", ChatService)
        database = app.state.services.get("database")

        token = await _session_for(app, client)
        headers = _bearer(token)
        project_id = await _create_project(client, headers, tmp_path)
        session_id = await _create_session(client, headers, project_id)

        async with database.session() as session, transaction(session):
            entity = await session.get(ChatSessionModel, session_id)
            entity.expires_at = utcnow() - timedelta(seconds=1)

        with pytest.raises(ValidationFailed):
            await chat.begin_turn(session_id, project_id=project_id, client_id=None, content="过期")

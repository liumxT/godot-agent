"""P1 DeepSeek 接入测试。

覆盖：Provider/模型/配置幂等登记、环境变量优先的密钥解析、
无密钥时在外部请求前失败、流式事件与用量/费用记录、流式取消。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from bootstrap.application import create_app
from config.settings import load_settings
from core.errors import ProviderNotConfigured
from infrastructure.database.service import DatabaseService
from infrastructure.secrets.store import EnvFirstSecretStore, MemorySecretStore
from modules.model_gateway.configuration import ProviderConfigurationService
from modules.model_gateway.gateway import ModelGatewayService
from modules.model_gateway.models import (
    CAPABILITY_JSON_SCHEMA,
    CAPABILITY_STREAMING,
    CAPABILITY_SUPPORTED,
    CAPABILITY_UNSUPPORTED,
    PROVIDER_TYPE_OPENAI_COMPATIBLE,
    REQUEST_CANCELLED,
)
from modules.model_gateway.providers.deepseek import (
    DEEPSEEK_CHAT_MODEL_KEY,
    DEEPSEEK_CREDENTIAL_REF,
    DEEPSEEK_DEFAULT_ENDPOINT,
    DEEPSEEK_SECRET_ENV_MAP,
    ensure_deepseek,
)
from modules.model_gateway.registry import ModelRegistryService
from modules.model_gateway.repository import ModelRequestRepository
from modules.model_gateway.routing import ModelRoutingService
from modules.model_gateway.schemas import (
    STREAM_COMPLETED,
    STREAM_CONTENT_DELTA,
    STREAM_STARTED,
    ModelInvocationRequest,
    ModelMessage,
    TextPart,
)
from modules.project_registry.service import ProjectRegistryService


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'p1.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


def _database(app) -> DatabaseService:
    return app.state.services.get("database", DatabaseService)


def _registry(app) -> ModelRegistryService:
    return app.state.services.get("model_registry_service", ModelRegistryService)


def _configuration(app) -> ProviderConfigurationService:
    return app.state.services.get("provider_configuration_service", ProviderConfigurationService)


def _secret_store(app):
    return app.state.services.get("secret_store")


async def _project(app, tmp_path: Path):
    root = tmp_path / "game"
    root.mkdir(exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    projects = app.state.services.get("project_registry_service", ProjectRegistryService)
    return await projects.register(project_root=str(root), name="P1 Demo")


def _gateway(app, handler) -> ModelGatewayService:
    return ModelGatewayService(
        _database(app),
        _secret_store(app),
        _registry(app),
        transport=httpx.MockTransport(handler),
        max_retries=0,
        default_timeout_seconds=5,
    )


def _stream_body() -> bytes:
    lines = [
        'data: {"choices":[{"delta":{"content":"Hel"}}]}',
        'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}',
        (
            'data: {"choices":[],"usage":{"prompt_tokens":100000,'
            '"completion_tokens":50000,"total_tokens":150000}}'
        ),
        "data: [DONE]",
        "",
    ]
    return ("\n".join(lines)).encode()


def _invocation(project_id: str, model) -> ModelInvocationRequest:
    return ModelInvocationRequest(
        project_id=project_id,
        model_id=model.model_id,
        model_key=model.model_key,
        messages=(ModelMessage(role="USER", content=(TextPart(text="hi"),)),),
        stream=True,
    )


def test_env_secret_store_prefers_environment(monkeypatch) -> None:
    base = MemorySecretStore()
    base.set(DEEPSEEK_CREDENTIAL_REF, "from-keyring")
    base.set("client.demo", "client-secret")
    store = EnvFirstSecretStore(base, DEEPSEEK_SECRET_ENV_MAP)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "from-env")
    assert store.get(DEEPSEEK_CREDENTIAL_REF) == "from-env"
    assert store.get("client.demo") == "client-secret"

    monkeypatch.delenv("DEEPSEEK_API_KEY")
    assert store.get(DEEPSEEK_CREDENTIAL_REF) == "from-keyring"


async def test_ensure_deepseek_registers_and_streams(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200, content=_stream_body(), headers={"content-type": "text/event-stream"}
        )

    async with _running(tmp_path) as app:
        registry = _registry(app)
        configuration = _configuration(app)
        secret_store = _secret_store(app)
        secret_store.set(DEEPSEEK_CREDENTIAL_REF, "test-key")

        setup = await ensure_deepseek(registry, configuration, secret_store)
        repeated = await ensure_deepseek(registry, configuration, secret_store)
        assert repeated.provider_id == setup.provider_id
        assert repeated.model_id == setup.model_id
        assert setup.credential_available and setup.configuration_ready

        provider = await registry.get_provider(setup.provider_id)
        assert provider.name == "deepseek"
        assert provider.provider_type == PROVIDER_TYPE_OPENAI_COMPATIBLE
        model = await registry.get_model(setup.model_id)
        assert model.model_key == DEEPSEEK_CHAT_MODEL_KEY
        assert model.price is not None
        assert model.price.input_price == Decimal("0.27")
        assert model.capability_status(CAPABILITY_STREAMING) == CAPABILITY_SUPPORTED
        assert model.capability_status(CAPABILITY_JSON_SCHEMA) == CAPABILITY_UNSUPPORTED

        config = await configuration.get(provider.provider_id)
        assert config is not None
        assert config.endpoint == DEEPSEEK_DEFAULT_ENDPOINT
        assert config.credential_ref == DEEPSEEK_CREDENTIAL_REF
        assert len(await configuration.list_versions(provider.provider_id)) == 1

        routing = app.state.services.get("model_routing_service", ModelRoutingService)
        selected = await routing.select_default()
        assert selected.selected_model_key == DEEPSEEK_CHAT_MODEL_KEY

        project = await _project(app, tmp_path)
        gateway = _gateway(app, handler)
        events = [event async for event in gateway.stream(_invocation(project.project_id, model))]

        assert events[0].type == STREAM_STARTED
        assert events[-1].type == STREAM_COMPLETED
        text = "".join(
            event.content_delta or "" for event in events if event.type == STREAM_CONTENT_DELTA
        )
        assert text == "Hello"
        assert len(calls) == 1
        assert str(calls[0].url) == "https://api.deepseek.com/v1/chat/completions"
        assert calls[0].headers["authorization"] == "Bearer test-key"

        usage = await gateway.usage_summary(project.project_id)
        assert usage.total_tokens == 150000
        cost = await gateway.cost_summary(project.project_id)
        assert cost.input_cost == Decimal("0.027")
        assert cost.output_cost == Decimal("0.055")
        assert cost.currencies == ("USD",)


async def test_missing_key_fails_before_external_request(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    async with _running(tmp_path) as app:
        registry = _registry(app)
        configuration = _configuration(app)
        secret_store = _secret_store(app)

        setup = await ensure_deepseek(registry, configuration, secret_store)
        assert setup.credential_available is False
        assert setup.configuration_ready is False
        assert await configuration.get(setup.provider_id) is None

        model = await registry.get_model(setup.model_id)
        project = await _project(app, tmp_path)
        gateway = _gateway(app, handler)
        with pytest.raises(ProviderNotConfigured):
            await gateway.generate(_invocation(project.project_id, model))
        assert calls == []


async def test_stream_cancel_marks_request_cancelled(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=_stream_body(), headers={"content-type": "text/event-stream"}
        )

    async with _running(tmp_path) as app:
        registry = _registry(app)
        configuration = _configuration(app)
        secret_store = _secret_store(app)
        secret_store.set(DEEPSEEK_CREDENTIAL_REF, "test-key")
        setup = await ensure_deepseek(registry, configuration, secret_store)
        model = await registry.get_model(setup.model_id)

        project = await _project(app, tmp_path)
        gateway = _gateway(app, handler)
        stream = gateway.stream(_invocation(project.project_id, model))
        started = await stream.__anext__()
        await stream.__anext__()
        await stream.aclose()

        async with _database(app).session() as session:
            entity = await ModelRequestRepository(session).get(started.request_id)
        assert entity is not None
        assert entity.status == REQUEST_CANCELLED

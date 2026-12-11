"""E13-B02：Agent Instance 级互斥与幂等启动（真实 API + asyncio 并发）。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from bootstrap.application import create_app
from config.settings import load_settings
from core.errors import AgentStateInvalid, NotFoundError
from infrastructure.security.bootstrap import BootstrapTokenStore
from modules.agent_runtime.model_binding import BoundModel
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.chat.agent_runner import ChatAgentRunner
from modules.model_gateway.registry import CapabilitySetting, ModelRegistryService
from modules.prompt.service import PromptService
from modules.task.service import AttemptService, TaskService

MODEL_CAPABILITIES = ("TEXT_INPUT", "TEXT_OUTPUT", "TOOL_CALLING", "STRUCTURED_OUTPUT")


class _HangingModelBinding:
    async def resolve(self, snapshot, **kwargs):
        return BoundModel(
            provider_id="mpr_fake",
            model_id="mdl_fake",
            model_key="fake-1",
            routing_reason="test-hanging",
        )

    async def generate(self, **kwargs):
        await asyncio.Event().wait()


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'e13mutex.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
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


async def _session_for(app, client, client_type: str) -> str:
    bootstrap = app.state.services.get("bootstrap_token", BootstrapTokenStore).token
    registered = await client.post(
        "/api/v1/clients",
        json={"client_type": client_type, "client_name": f"E13 {client_type}"},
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
    provider = await registry.register_provider(name="fake-provider", provider_type="OPENAI")
    await registry.register_model(
        provider_id=provider.provider_id,
        model_key="fake-1",
        display_name="Fake Model",
        context_window=16000,
        max_output_tokens=1024,
        capabilities={
            name: CapabilitySetting(support_status="SUPPORTED", evidence_source="test-fixture")
            for name in MODEL_CAPABILITIES
        },
    )


async def _project_and_task(app, client, headers, tmp_path: Path) -> tuple[str, str]:
    root = tmp_path / "e13_mutex_project"
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    created = await client.post(
        "/api/v1/projects",
        json={"project_root": str(root), "name": "E13 Mutex"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    project_id = created.json()["project_id"]

    prompts = app.state.services.get("prompt_service", PromptService)
    await prompts.create(name="e13_mutex_prompt", category="AGENT", content="You are an E13 agent.")
    tasks = app.state.services.get("task_service", TaskService)
    task = await tasks.create(project_id=project_id, title="E13 mutex task")
    return project_id, task.task_id


async def _definition(client, headers) -> str:
    created = await client.post(
        "/api/v1/agents/definitions",
        json={
            "name": "e13_mutex_agent",
            "prompt_profile_id": "e13_mutex_prompt",
            "capabilities": ["task_analysis"],
            "tool_whitelist": [],
            "permission_ceiling": "R0",
            "budget": {"max_iterations": 8},
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    definition_id = created.json()["definition_id"]
    published = await client.post(
        f"/api/v1/agents/definitions/{definition_id}/publish", headers=headers
    )
    assert published.status_code == 200, published.text
    return definition_id


async def _instance(app, client, headers, definition_id: str, task_id: str) -> str:
    attempts = app.state.services.get("task_attempt_service", AttemptService)
    attempt = await attempts.create(task_id)
    created = await client.post(
        "/api/v1/agents/instances",
        json={
            "definition_id": definition_id,
            "task_id": task_id,
            "attempt_id": attempt.attempt_id,
        },
        headers=headers,
    )
    assert created.status_code == 200, created.text
    return created.json()["instance_id"]


async def _execution_count(client, headers, instance_id: str) -> int:
    for _ in range(100):
        response = await client.get(
            f"/api/v1/agents/instances/{instance_id}/executions", headers=headers
        )
        if response.json()["items"]:
            return len(response.json()["items"])
        await asyncio.sleep(0.02)
    return 0


def _instrument_loop(app) -> list[str]:
    """记录真实执行循环的启动次数（Loop.run 调用）。"""

    agent_loop = app.state.services.get("agent_execution_loop")
    agent_loop._models = _HangingModelBinding()
    calls: list[str] = []
    original = agent_loop.run

    async def counted(instance_id: str):
        calls.append(instance_id)
        return await original(instance_id)

    agent_loop.run = counted
    return calls


async def test_repeated_start_creates_single_execution(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        responses = [
            await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
            for _ in range(3)
        ]
        assert [r.status_code for r in responses] == [200, 200, 200]

        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        assert calls == [instance_id]
        assert await _execution_count(client, headers, instance_id) == 1


async def test_concurrent_start_and_resume_share_single_execution(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)

        created_instance = await _instance(app, client, headers, definition_id, task_id)
        start_url = f"/api/v1/agents/instances/{created_instance}/start"
        burst = await asyncio.gather(*(client.post(start_url, headers=headers) for _ in range(5)))
        assert [response.status_code for response in burst] == [200] * 5
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        assert calls == [created_instance]
        assert await _execution_count(client, headers, created_instance) == 1

        running_instance = await _instance(app, client, headers, definition_id, task_id)
        started = await client.post(
            f"/api/v1/agents/instances/{running_instance}/start", headers=headers
        )
        assert started.status_code == 200, started.text
        assert await _execution_count(client, headers, running_instance) == 1

        mixed = await asyncio.gather(
            client.post(f"/api/v1/agents/instances/{running_instance}/start", headers=headers),
            client.post(
                f"/api/v1/agents/instances/{running_instance}/resume",
                json={},
                headers=headers,
            ),
        )
        assert [response.status_code for response in mixed] == [200, 200]
        await asyncio.sleep(0.2)
        assert calls.count(running_instance) == 1
        assert await _execution_count(client, headers, running_instance) == 1

        repeated_resume = [
            await client.post(
                f"/api/v1/agents/instances/{running_instance}/resume",
                json={},
                headers=headers,
            )
            for _ in range(2)
        ]
        assert [response.status_code for response in repeated_resume] == [200, 200]
        await asyncio.sleep(0.2)
        assert calls.count(running_instance) == 1


async def test_instances_run_in_parallel_and_registry_clears_on_shutdown(tmp_path: Path) -> None:
    registry: AgentInstanceRunRegistry | None = None
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        first = await _instance(app, client, headers, definition_id, task_id)
        second = await _instance(app, client, headers, definition_id, task_id)

        started = await asyncio.gather(
            client.post(f"/api/v1/agents/instances/{first}/start", headers=headers),
            client.post(f"/api/v1/agents/instances/{second}/start", headers=headers),
        )
        assert [response.status_code for response in started] == [200, 200]

        for _ in range(100):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.02)
        assert sorted(calls) == sorted([first, second])
        assert await _execution_count(client, headers, first) == 1
        assert await _execution_count(client, headers, second) == 1

        registry = app.state.services.get("agent_run_registry", AgentInstanceRunRegistry)
        assert set(registry.active_instances) == {first, second}

    assert registry is not None
    assert registry.active_instances == ()


async def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("等待条件超时")


def _chat_runner(app) -> ChatAgentRunner:
    return app.state.services.get("chat_agent_runner", ChatAgentRunner)


def _registry(app) -> AgentInstanceRunRegistry:
    return app.state.services.get("agent_run_registry", AgentInstanceRunRegistry)


async def test_chat_inline_claim_blocks_api_start(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        release = asyncio.Event()

        async def body() -> None:
            await release.wait()

        chat_task = _chat_runner(app)._spawn_loop(instance_id, body())
        await asyncio.sleep(0)

        started = await client.post(
            f"/api/v1/agents/instances/{instance_id}/start", headers=headers
        )
        assert started.status_code == 200
        await asyncio.sleep(0.2)
        assert calls == []
        assert _registry(app).is_running(instance_id)

        release.set()
        await chat_task
        assert _registry(app).active_instances == ()


async def test_api_running_blocks_chat_inline(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        started = await client.post(
            f"/api/v1/agents/instances/{instance_id}/start", headers=headers
        )
        assert started.status_code == 200
        await _wait_until(lambda: calls == [instance_id])

        runner = _chat_runner(app)
        blocked = runner._spawn_loop(instance_id, runner._loop.run(instance_id))
        with pytest.raises(AgentStateInvalid):
            await blocked

        await asyncio.sleep(0.2)
        assert calls == [instance_id]
        assert _registry(app).is_running(instance_id)


async def test_resume_rejects_when_old_loop_ignores_cancel(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        started = await client.post(
            f"/api/v1/agents/instances/{instance_id}/start", headers=headers
        )
        assert started.status_code == 200
        await _wait_until(lambda: calls == [instance_id])

        paused = await client.post(f"/api/v1/agents/instances/{instance_id}/pause", headers=headers)
        assert paused.status_code == 200

        registry = _registry(app)
        await registry.cancel(instance_id)
        await _wait_until(lambda: not registry.is_running(instance_id))

        token = registry.try_claim(instance_id)
        assert token is not None
        release = asyncio.Event()

        async def stubborn() -> None:
            while True:
                try:
                    await release.wait()
                    return
                except asyncio.CancelledError:
                    continue

        stubborn_task = registry.run(
            instance_id=instance_id,
            token=token,
            coro=stubborn(),
            name="test-stubborn-loop",
        )
        await asyncio.sleep(0)
        before = len(calls)

        resumed = await client.post(
            f"/api/v1/agents/instances/{instance_id}/resume",
            json={},
            headers=headers,
        )
        assert resumed.status_code == 409
        error = resumed.json()["error"]
        assert error["code"] == "AGENT_STATE_INVALID"
        assert error["details"]["reason"] == "AGENT_INSTANCE_BUSY"
        assert len(calls) == before

        release.set()
        await stubborn_task
        assert registry.active_instances == ()


async def test_spawn_failure_returns_stable_code_and_releases_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        registry = _registry(app)

        def boom(**kwargs) -> None:
            raise RuntimeError("后台任务管理器已关闭")

        capsys.readouterr()
        monkeypatch.setattr(registry, "run", boom)
        try:
            failed = await client.post(
                f"/api/v1/agents/instances/{instance_id}/start", headers=headers
            )
        finally:
            monkeypatch.undo()
        captured = capsys.readouterr().out

        assert failed.status_code == 500
        body = failed.json()["error"]
        assert body["code"] == "AGENT_LOOP_SPAWN_FAILED"
        assert body["details"]["instance_id"] == instance_id
        assert "Traceback" not in failed.text
        assert "后台任务管理器已关闭" not in failed.text
        assert registry.active_instances == ()
        assert "AGENT_LOOP_SPAWN_FAILED" in captured
        assert "RuntimeError" in captured

        retry = await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        assert retry.status_code == 200
        await _wait_until(lambda: calls == [instance_id])


async def test_claim_released_when_lifecycle_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(tmp_path) as (app, client):
        calls = _instrument_loop(app)
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        registry = _registry(app)
        lifecycle = app.state.services.get("agent_lifecycle_service")

        async def missing(instance_id: str):
            raise NotFoundError("实例已被删除", details={"instance_id": instance_id})

        monkeypatch.setattr(lifecycle, "initialize", missing)
        failed = await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        monkeypatch.undo()

        assert failed.status_code == 404
        assert failed.json()["error"]["code"] == "NOT_FOUND"
        assert registry.active_instances == ()

        retry = await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        assert retry.status_code == 200
        await _wait_until(lambda: calls == [instance_id])


async def test_claim_released_on_database_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        registry = _registry(app)
        lifecycle = app.state.services.get("agent_lifecycle_service")

        async def broken(instance_id: str):
            raise OperationalError("SELECT 1", {}, Exception("db down"))

        monkeypatch.setattr(lifecycle, "initialize", broken)
        try:
            with pytest.raises(OperationalError):
                await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        finally:
            monkeypatch.undo()

        assert registry.active_instances == ()

        retry = await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        assert retry.status_code == 200


async def test_claim_released_when_status_refresh_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers = _bearer(await _session_for(app, client, "admin"))
        _, task_id = await _project_and_task(app, client, headers, tmp_path)
        definition_id = await _definition(client, headers)
        instance_id = await _instance(app, client, headers, definition_id, task_id)

        registry = _registry(app)
        lifecycle = app.state.services.get("agent_lifecycle_service")
        instances = app.state.services.get("agent_instance_service")
        original_get = instances.get
        calls = {"count": 0}

        async def conflict(instance_id: str):
            raise AgentStateInvalid("状态冲突")

        async def flaky_get(instance_id: str):
            calls["count"] += 1
            if calls["count"] >= 2:
                raise RuntimeError("刷新状态失败")
            return await original_get(instance_id)

        monkeypatch.setattr(lifecycle, "initialize", conflict)
        monkeypatch.setattr(instances, "get", flaky_get)
        try:
            with pytest.raises(RuntimeError):
                await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        finally:
            monkeypatch.undo()

        assert registry.active_instances == ()

        retry = await client.post(f"/api/v1/agents/instances/{instance_id}/start", headers=headers)
        assert retry.status_code == 200

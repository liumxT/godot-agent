"""E13-B05：Tool UNKNOWN / 超时复核专项。

覆盖三条判据：

1. 同一幂等键的并发提交只能产生一次副作用（补齐幂等键复用测试）；
2. 核验无法给出结论（inspect 返回 None）时保持 UNKNOWN，不得当 FAILED 重跑；
3. 只有核验明确 FAILED 才允许同一幂等键重跑。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from bootstrap.application import create_app
from config.settings import load_settings
from modules.access.service import ProjectAccessService
from modules.client.service import ClientService
from modules.project_registry.service import ProjectRegistryService
from modules.session.service import SessionService
from modules.tool.adapters import (
    AdapterResult,
    ToolAdapterRegistry,
    ToolDispatchContext,
    VerificationCheck,
)
from modules.tool.execution import ToolExecutionRequest, ToolExecutionService
from modules.tool.idempotency import build_idempotency_key
from modules.tool.models import (
    EXECUTION_FAILED,
    EXECUTION_SUCCEEDED,
    EXECUTION_TIMEOUT,
    EXECUTION_UNKNOWN,
)
from modules.tool.registry import ToolRegistryService, ToolView

INPUT_SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string", "minLength": 1}},
    "required": ["path"],
    "additionalProperties": False,
}
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"status": {"type": "string"}},
    "required": ["status"],
}
RESOURCE = "file:res://main.gd"


class FakeAdapter:
    name = "e13-b05"

    def __init__(self) -> None:
        self.executions: list[ToolDispatchContext] = []
        self.inspections: list[ToolDispatchContext] = []
        self.executor = None
        self.inspector = None

    def supports(self, tool) -> bool:
        return tool.category == "CODE"

    async def execute(self, context: ToolDispatchContext) -> AdapterResult:
        self.executions.append(context)
        if self.executor is not None:
            return await self.executor(context)
        return _success_result()

    async def inspect(self, context: ToolDispatchContext) -> AdapterResult | None:
        self.inspections.append(context)
        if self.inspector is not None:
            return await self.inspector(context)
        return None


def _success_result() -> AdapterResult:
    return AdapterResult(
        status=EXECUTION_SUCCEEDED,
        output={"status": "SUCCEEDED"},
        checks=(VerificationCheck("FILE_STATE", True, "res://main.gd"),),
    )


def _failed_result() -> AdapterResult:
    return AdapterResult(
        status=EXECUTION_FAILED,
        error_code="TOOL_EXECUTION_FAILED",
        error_message="adapter 明确失败",
        checks=(VerificationCheck("FILE_STATE", False, "未写入"),),
    )


async def _async_value(value):
    return value


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'e13-b05.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


async def _project(app, tmp_path: Path):
    root = tmp_path / "game"
    root.mkdir(exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    projects = app.state.services.get("project_registry_service", ProjectRegistryService)
    return await projects.register(project_root=str(root), name="E13 B05")


async def _actor(app) -> tuple[str, str]:
    clients = app.state.services.get("client_service", ClientService)
    registered = await clients.register(client_type="godot_editor", client_name="Editor")
    issued = await app.state.services.get("session_service", SessionService).create(
        registered.client_id
    )
    return issued.session.session_id, registered.client_id


async def _grant(app, project_id: str, session_id: str, client_id: str) -> None:
    access = app.state.services.get("project_access_service", ProjectAccessService)
    await access.grant(
        project_id=project_id,
        session_id=session_id,
        client_id=client_id,
        access_level="editor",
        granted_by="owner_1",
    )


async def _register_tool(app, *, timeout_seconds: int = 10) -> ToolView:
    return await app.state.services.get("tool_registry_service", ToolRegistryService).register(
        name="e13b05.write",
        category="CODE",
        description="B05 probe tool",
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        risk_level="R1",
        required_permissions=("project.write",),
        execution_mode="SYNC",
        timeout_seconds=timeout_seconds,
        idempotency_policy="KEYED",
    )


def _adapter(app) -> FakeAdapter:
    adapter = FakeAdapter()
    app.state.services.get("tool_adapter_registry", ToolAdapterRegistry).register(adapter)
    return adapter


def _executor(app) -> ToolExecutionService:
    return app.state.services.get("tool_execution_service", ToolExecutionService)


def _request(project_id: str, tool, session_id: str, client_id: str, key: str):
    return ToolExecutionRequest(
        project_id=project_id,
        tool_id=tool.tool_id,
        tool_version=tool.version,
        input={"path": "res://main.gd"},
        session_id=session_id,
        client_id=client_id,
        actor_id="user_1",
        resource_scope=(RESOURCE,),
        idempotency_key=key,
    )


async def _keyed_request(app, tmp_path: Path, *, timeout_seconds: int = 10):
    project = await _project(app, tmp_path)
    adapter = _adapter(app)
    tool = await _register_tool(app, timeout_seconds=timeout_seconds)
    session_id, client_id = await _actor(app)
    await _grant(app, project.project_id, session_id, client_id)
    key = build_idempotency_key(
        project_id=project.project_id, tool_id=tool.tool_id, logical_operation_id="op-b05"
    )
    return project, adapter, tool, _request(project.project_id, tool, session_id, client_id, key)


async def test_concurrent_duplicate_key_executes_once(tmp_path: Path) -> None:
    """同一幂等键并发提交只能产生一次副作用，后到请求复用首个执行。"""

    async with _running(tmp_path) as app:
        _, adapter, _, request = await _keyed_request(app, tmp_path)

        async def slow(context: ToolDispatchContext) -> AdapterResult:
            await asyncio.sleep(0.1)
            return _success_result()

        adapter.executor = slow

        first, second = await asyncio.gather(
            _executor(app).execute(request), _executor(app).execute(request)
        )

        assert len(adapter.executions) == 1
        assert first.execution_id == second.execution_id
        assert {first.reused, second.reused} == {False, True}
        assert first.status == EXECUTION_SUCCEEDED
        assert second.status == EXECUTION_SUCCEEDED


async def test_unknown_without_inspection_is_not_rerun(tmp_path: Path) -> None:
    """核验无法判断时保持 UNKNOWN，重复请求不得再次执行工具。"""

    async with _running(tmp_path) as app:
        _, adapter, _, request = await _keyed_request(app, tmp_path)

        async def explode(context: ToolDispatchContext) -> AdapterResult:
            raise RuntimeError("editor disconnected")

        adapter.executor = explode
        adapter.inspector = lambda context: _async_value(None)

        first = await _executor(app).execute(request)
        assert first.status == EXECUTION_UNKNOWN
        assert first.verification_status == "UNKNOWN"

        second = await _executor(app).execute(request)
        assert second.reused is True
        assert second.execution_id == first.execution_id
        assert second.status == EXECUTION_UNKNOWN
        assert second.verification_status == "UNKNOWN"
        assert len(adapter.executions) == 1
        assert len(adapter.inspections) == 1


async def test_timeout_without_inspection_stays_unknown_and_is_not_rerun(tmp_path: Path) -> None:
    """超时且无法核验时保持 UNKNOWN，重复请求不得直接重跑。"""

    async with _running(tmp_path) as app:
        _, adapter, _, request = await _keyed_request(app, tmp_path, timeout_seconds=1)

        async def slow(context: ToolDispatchContext) -> AdapterResult:
            await asyncio.sleep(1.5)
            return _success_result()

        adapter.executor = slow
        adapter.inspector = lambda context: _async_value(None)

        first = await _executor(app).execute(request)
        assert first.status == EXECUTION_TIMEOUT
        assert first.verification_status == "UNKNOWN"

        second = await _executor(app).execute(request)
        assert second.reused is True
        assert second.execution_id == first.execution_id
        assert second.status == EXECUTION_UNKNOWN
        assert len(adapter.executions) == 1
        assert len(adapter.inspections) == 1


async def test_rerun_allowed_only_after_verified_failure(tmp_path: Path) -> None:
    """核验明确 FAILED 才允许同一幂等键重跑，并生成新的执行记录。"""

    async with _running(tmp_path) as app:
        _, adapter, _, request = await _keyed_request(app, tmp_path)
        adapter.executor = lambda context: _async_value(_failed_result())

        first = await _executor(app).execute(request)
        assert first.status == EXECUTION_FAILED
        assert first.verification_status == "FAILED"

        adapter.executor = lambda context: _async_value(_success_result())
        second = await _executor(app).execute(request)

        assert second.reused is False
        assert second.execution_id != first.execution_id
        assert second.status == EXECUTION_SUCCEEDED
        assert len(adapter.executions) == 2

"""E6-T07–T11 Execution Loop / Plan / Context / Model / Tool Binding 测试。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from bootstrap.application import create_app
from config.settings import load_settings
from modules.access.service import ProjectAccessService
from modules.agent_runtime.budget import BudgetManager
from modules.agent_runtime.checkpoint import CheckpointService
from modules.agent_runtime.context_binding import AgentContextBindingService
from modules.agent_runtime.events import AgentEventService
from modules.agent_runtime.execution import AgentExecutionService
from modules.agent_runtime.instance import AgentInstanceService
from modules.agent_runtime.lifecycle import AgentLifecycleService
from modules.agent_runtime.loop import (
    _RECOVERABLE_TOOL_ERRORS,
    AgentExecutionLoop,
    _RunState,
    _tool_failure_feedback,
)
from modules.agent_runtime.model_binding import AgentModelBindingService
from modules.agent_runtime.planning import PlanningService
from modules.agent_runtime.service import DefinitionRegistryService
from modules.agent_runtime.tool_binding import AgentToolBindingService
from modules.client.service import ClientService
from modules.model_gateway.registry import CapabilitySetting, ModelRegistryService
from modules.model_gateway.routing import ModelRoutingService
from modules.model_gateway.schemas import ModelResponse, ModelUsage
from modules.project_registry.service import ProjectRegistryService
from modules.prompt.service import PromptService
from modules.session.service import SessionService
from modules.task.service import AttemptService, TaskService
from modules.tool.adapters import AdapterResult, ToolAdapterRegistry, ToolDispatchContext
from modules.tool.models import EXECUTION_TIMEOUT
from modules.tool.registry import ToolRegistryService

MODEL_CAPABILITIES = ("TEXT_INPUT", "TEXT_OUTPUT", "TOOL_CALLING", "STRUCTURED_OUTPUT")


class _FakeGateway:
    """按脚本返回模型响应的假 Gateway。"""

    def __init__(self, script: list[Any]) -> None:
        self.script = list(script)
        self.requests: list[Any] = []

    async def generate(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        if not self.script:
            raise AssertionError("FakeGateway 脚本已用尽")
        item = self.script.pop(0)
        status = "SUCCEEDED"
        usage = None
        if isinstance(item, tuple):
            status, item = item
        if isinstance(item, dict):
            usage = ModelUsage(
                input_tokens=int(item.get("input_tokens") or 0),
                output_tokens=int(item.get("output_tokens") or 0),
            )
            item = item.get("content", "")
        return ModelResponse(
            request_id=f"mreq_{len(self.requests)}",
            provider_id="mpr_fake",
            model_id="mdl_fake",
            status=status,
            content=item,
            finish_reason="STOP",
            usage=usage,
        )


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'e6loop.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


def _service(app, name: str, expected):
    return app.state.services.get(name, expected)


async def _register_model(app) -> None:
    registry = _service(app, "model_registry_service", ModelRegistryService)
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


async def _session(app) -> tuple[str, str]:
    clients = _service(app, "client_service", ClientService)
    registered = await clients.register(client_type="godot_editor", client_name="Editor")
    issued = await _service(app, "session_service", SessionService).create(registered.client_id)
    return issued.session.session_id, registered.client_id


async def _prepare(
    app,
    tmp_path: Path,
    *,
    name: str = "generic_agent",
    tools: tuple[str, ...] = ("file.read",),
    risk_ceiling: str = "R2",
    budget: dict[str, int] | None = None,
):
    projects = _service(app, "project_registry_service", ProjectRegistryService)
    prompts = _service(app, "prompt_service", PromptService)
    definitions = _service(app, "agent_definition_registry_service", DefinitionRegistryService)
    tasks = _service(app, "task_service", TaskService)
    attempts = _service(app, "task_attempt_service", AttemptService)
    instances = _service(app, "agent_instance_service", AgentInstanceService)

    root = tmp_path / f"project_{name}"
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    source = root / "src"
    source.mkdir(exist_ok=True)
    (source / "player.gd").write_text("extends Node\n", encoding="utf-8")
    project = await projects.register(project_root=str(root), name=f"E6 {name}")
    await prompts.create(
        name=f"{name}_prompt",
        category="AGENT",
        content="You are a generic game development agent.",
    )
    definition = await definitions.create(
        name=name,
        model_policy_id="default_agent_policy",
        prompt_profile_id=f"{name}_prompt",
        prompt_version=1,
        capabilities=("task_analysis", "planning", "tool_execution", "result_summary"),
        tool_whitelist=tools,
        permission_ceiling=risk_ceiling,
        budget=budget,
    )
    await definitions.publish(definition.definition_id)
    task = await tasks.create(project_id=project.project_id, title="Build a platformer")
    attempt = await attempts.create(task.task_id)
    session_id, client_id = await _session(app)
    await _service(app, "project_access_service", ProjectAccessService).grant(
        project_id=project.project_id,
        session_id=session_id,
        client_id=client_id,
        access_level="editor",
        granted_by="owner_1",
    )
    instance = await instances.create_for_attempt(
        definition_id=definition.definition_id,
        task_id=task.task_id,
        attempt_id=attempt.attempt_id,
        session_id=session_id,
        client_id=client_id,
    )
    return {
        "project": project,
        "definition": definition,
        "task": task,
        "attempt": attempt,
        "instance": instance,
    }


def _loop(app, gateway) -> AgentExecutionLoop:
    services = app.state.services
    return AgentExecutionLoop(
        instances=services.get("agent_instance_service", AgentInstanceService),
        lifecycle=services.get("agent_lifecycle_service", AgentLifecycleService),
        executions=services.get("agent_execution_service", AgentExecutionService),
        events=services.get("agent_event_service", AgentEventService),
        planning=services.get("agent_planning_service", PlanningService),
        context=services.get("agent_context_binding_service", AgentContextBindingService),
        models=AgentModelBindingService(
            definitions=services.get(
                "agent_definition_registry_service", DefinitionRegistryService
            ),
            routing=services.get("model_routing_service", ModelRoutingService),
            gateway=gateway,
        ),
        tools=services.get("agent_tool_binding_service", AgentToolBindingService),
        budget=services.get("agent_budget_manager", BudgetManager),
        checkpoints=services.get("agent_checkpoint_service", CheckpointService),
    )


async def test_loop_plans_executes_tool_and_completes(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        gateway = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "CREATE_PLAN",
                        "objective": "读取玩家脚本",
                        "steps": [
                            {
                                "type": "TOOL_EXECUTION",
                                "description": "读取 player.gd",
                            }
                        ],
                    }
                ),
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "src/player.gd"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "done"}),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        assert result.iterations == 3
        assert len(gateway.requests) == 3
        assert gateway.requests[0].system_instructions.startswith("You are a generic")
        assert gateway.requests[0].tools
        assert any(
            message.role == "USER" and "计划已创建" in message.text()
            for message in gateway.requests[1].messages
        )
        assert any(
            message.role == "USER" and "工具 file.read 执行成功" in message.text()
            for message in gateway.requests[2].messages
        )

        instances = _service(app, "agent_instance_service", AgentInstanceService)
        instance = await instances.get(ctx["instance"].instance_id)
        assert instance.status == "COMPLETED"

        executions = _service(app, "agent_execution_service", AgentExecutionService)
        execution = await executions.latest_for_instance(ctx["instance"].instance_id)
        assert execution is not None
        assert execution.status == "COMPLETED"

        planning = _service(app, "agent_planning_service", PlanningService)
        plans = await planning.list_plans(execution.execution_id)
        assert len(plans) == 1
        assert plans[0].status == "COMPLETED"
        assert plans[0].steps[0].status == "COMPLETED"
        assert plans[0].steps[0].tool_execution_id is not None

        events = _service(app, "agent_event_service", AgentEventService)
        event_types = [
            item.event_type for item in await events.list_after(ctx["instance"].instance_id)
        ]
        for expected in (
            "EXECUTION_STARTED",
            "PLAN_CREATED",
            "STEP_CREATED",
            "STEP_STARTED",
            "TOOL_REQUEST_STARTED",
            "TOOL_REQUEST_COMPLETED",
            "STEP_COMPLETED",
            "EXECUTION_COMPLETED",
        ):
            assert expected in event_types


async def test_loop_pauses_at_token_checkpoint(tmp_path: Path) -> None:
    """token 不再硬失败：达到检查点后暂停等待用户确认。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        gateway = _FakeGateway(
            [
                {
                    "content": json.dumps({"action": "COMPLETE_EXECUTION", "summary": "done"}),
                    "input_tokens": 10,
                    "output_tokens": 0,
                }
            ]
        )
        result = await _loop(app, gateway).run(
            ctx["instance"].instance_id,
            budget_override={"token_checkpoint_interval": 5},
        )

        assert result.status == "WAITING_APPROVAL", result
        assert result.reason == "TOKEN_CHECKPOINT"

        events = _service(app, "agent_event_service", AgentEventService)
        checkpoint_events = [
            event
            for event in await events.list_after(ctx["instance"].instance_id)
            if getattr(event, "event_type", "") == "APPROVAL_REQUESTED"
            and (getattr(event, "payload", None) or {}).get("source") == "TOKEN_CHECKPOINT"
        ]
        assert checkpoint_events


async def test_loop_recovers_from_unstructured_model_output(tmp_path: Path) -> None:
    """首次输出非 JSON 时回灌纠错提示并重试一次，第二轮成功则继续执行。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        gateway = _FakeGateway(
            ["请帮我修改项目", json.dumps({"action": "COMPLETE_EXECUTION", "summary": "done"})]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        assert result.iterations == 2
        assert len(gateway.requests) == 2
        assert any(
            message.role == "USER" and "不是可执行的 Agent Action" in message.text()
            for message in gateway.requests[1].messages
        )
        events = _service(app, "agent_event_service", AgentEventService)
        failures = [
            event
            for event in await events.list_after(ctx["instance"].instance_id)
            if event.event_type == "ACTION_PARSE_FAILED"
        ]
        assert len(failures) == 1
        assert failures[0].payload["recoverable"] is True
        assert "请帮我修改项目" in failures[0].payload["content_preview"]


async def test_loop_recovers_from_sensitive_file_denial(tmp_path: Path) -> None:
    """敏感文件被拒属于可恢复错误：回灌原因后模型可改用其他工具继续。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        gateway = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "res://project.godot"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "改用项目设置工具"}),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        assert result.iterations == 2
        assert len(gateway.requests) == 2
        feedback = "\n".join(
            message.text() for message in gateway.requests[1].messages if message.role == "USER"
        )
        assert "敏感文件" in feedback
        assert "godot.project.get_settings" in feedback

        events = _service(app, "agent_event_service", AgentEventService)
        tool_events = [
            event
            for event in await events.list_after(ctx["instance"].instance_id)
            if event.event_type == "TOOL_REQUEST_COMPLETED"
        ]
        assert tool_events[-1].payload["status"] == "FAILED"
        assert tool_events[-1].payload["error_code"] == "FILE_PATH_DENIED"
        assert "敏感文件名" in tool_events[-1].payload["error"]


async def test_loop_extends_recovery_for_missing_paths(tmp_path: Path) -> None:
    """FILE_NOT_FOUND 放宽到 4 次，并把「先列根目录」的提示回灌给模型。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        missing = json.dumps(
            {
                "action": "EXECUTE_TOOL",
                "tool": "file.read",
                "input": {"path": "res://missing.gd"},
            }
        )
        gateway = _FakeGateway([missing, missing, missing, missing])
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "FAILED"
        assert result.reason == "FILE_NOT_FOUND"
        assert len(gateway.requests) == 4
        retry_text = "\n".join(
            part.text
            for message in gateway.requests[1].messages
            for part in message.content
            if hasattr(part, "text")
        )
        assert "立即调用 file.list" in retry_text


async def test_loop_recovers_from_invalid_tool_input(tmp_path: Path) -> None:
    """参数不符合 Schema 属于可恢复错误：回灌具体校验错误，模型补齐参数后继续。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, tools=("file.search",))
        gateway = _FakeGateway(
            [
                json.dumps({"action": "EXECUTE_TOOL", "tool": "file.search", "input": {}}),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已补全参数"}),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        assert result.iterations == 2
        feedback = "\n".join(
            message.text() for message in gateway.requests[1].messages if message.role == "USER"
        )
        assert "TOOL_INPUT_INVALID" in feedback
        assert "pattern" in feedback

        events = _service(app, "agent_event_service", AgentEventService)
        started = [
            event
            for event in await events.list_after(ctx["instance"].instance_id)
            if event.event_type == "TOOL_REQUEST_STARTED"
        ]
        assert started == []


async def test_loop_validates_input_before_requesting_approval(tmp_path: Path) -> None:
    """写工具参数非法时应先回灌校验错误，绝不能生成审批/变更集。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, tools=("file.create",))
        gateway = _FakeGateway(
            [
                json.dumps({"action": "EXECUTE_TOOL", "tool": "file.create", "input": {}}),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已补齐参数"}),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        events = await _service(app, "agent_event_service", AgentEventService).list_after(
            ctx["instance"].instance_id
        )
        assert all(event.event_type != "APPROVAL_REQUESTED" for event in events)
        feedback = "\n".join(
            message.text() for message in gateway.requests[1].messages if message.role == "USER"
        )
        assert "TOOL_INPUT_INVALID" in feedback


async def test_loop_fails_after_repeated_tool_failure(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        denial = json.dumps(
            {
                "action": "EXECUTE_TOOL",
                "tool": "file.read",
                "input": {"path": "res://project.godot"},
            }
        )
        gateway = _FakeGateway([denial, denial, denial])
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "FAILED"
        assert result.reason == "FILE_PATH_DENIED"
        assert len(gateway.requests) == 3


async def test_loop_fails_after_unstructured_retry(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        gateway = _FakeGateway(["请帮我修改项目", "仍然只返回自然语言", "还是自然语言"])
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "FAILED"
        assert result.reason == "AGENT_ACTION_INVALID"
        assert len(gateway.requests) == 3
        instances = _service(app, "agent_instance_service", AgentInstanceService)
        assert (await instances.get(ctx["instance"].instance_id)).status == "FAILED"
        events = _service(app, "agent_event_service", AgentEventService)
        failures = [
            event
            for event in await events.list_after(ctx["instance"].instance_id)
            if event.event_type == "ACTION_PARSE_FAILED"
        ]
        assert len(failures) == 3
        assert [item.payload["recoverable"] for item in failures] == [True, True, False]


async def test_loop_waits_for_approval_on_high_risk_tool(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        await _register_model(app)
        tools = _service(app, "tool_registry_service", ToolRegistryService)
        await tools.register(
            name="test.write_file",
            category="FILE_SYSTEM",
            description="write file",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "minLength": 1}},
                "required": ["path"],
                "additionalProperties": False,
            },
            output_schema={"type": "object", "properties": {"status": {"type": "string"}}},
            risk_level="R3",
            required_permissions=("project.write",),
        )
        ctx = await _prepare(
            app,
            tmp_path,
            name="risky_agent",
            tools=("test.write_file",),
            risk_ceiling="R3",
        )
        gateway = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "test.write_file",
                        "input": {"path": "project.godot"},
                        "resource_scope": ["file:res://project.godot"],
                    }
                )
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "WAITING_APPROVAL"
        instances = _service(app, "agent_instance_service", AgentInstanceService)
        assert (await instances.get(ctx["instance"].instance_id)).status == "WAITING_APPROVAL"
        executions = _service(app, "agent_execution_service", AgentExecutionService)
        execution = await executions.latest_for_instance(ctx["instance"].instance_id)
        assert execution is not None
        assert execution.status == "WAITING_APPROVAL"


async def test_replay_pending_action_keeps_recovery_state() -> None:
    """审批后重放失败时必须带上 state，否则可恢复错误会变成整轮失败。"""

    class _StubCheckpoints:
        async def latest(self, instance_id: str) -> Any:
            return SimpleNamespace(
                state={
                    "pending_action": {
                        "tool_id": "tol_pending",
                        "input": {},
                        "resource_scope": [],
                    }
                }
            )

    class _StubBudget:
        async def persist(self, *args: Any, **kwargs: Any) -> None:
            return None

    loop = AgentExecutionLoop(
        instances=None,  # type: ignore[arg-type]
        lifecycle=None,  # type: ignore[arg-type]
        executions=None,  # type: ignore[arg-type]
        events=None,  # type: ignore[arg-type]
        planning=None,  # type: ignore[arg-type]
        context=None,  # type: ignore[arg-type]
        models=None,  # type: ignore[arg-type]
        tools=None,  # type: ignore[arg-type]
        budget=_StubBudget(),  # type: ignore[arg-type]
        checkpoints=_StubCheckpoints(),  # type: ignore[arg-type]
    )
    state = _RunState()
    captured: dict[str, Any] = {}

    async def fake_dispatch(*args: Any, **kwargs: Any) -> tuple[None, None]:
        captured["state"] = kwargs.get("state")
        captured["history"] = kwargs.get("history")
        return None, None

    async def fake_checkpoint(*args: Any, **kwargs: Any) -> None:
        return None

    loop._dispatch = fake_dispatch  # type: ignore[method-assign]
    loop._checkpoint = fake_checkpoint  # type: ignore[method-assign]
    outcome = await loop._replay_pending_action(
        SimpleNamespace(instance_id="agin_replay"),  # type: ignore[arg-type]
        SimpleNamespace(),  # type: ignore[arg-type]
        SimpleNamespace(execution_id="agex_replay"),  # type: ignore[arg-type]
        0,
        SimpleNamespace(),  # type: ignore[arg-type]
        approval_id=None,
        changeset_id=None,
        history=[],
        state=state,
    )

    assert outcome is None
    assert captured["state"] is state
    assert captured["history"] == []


async def test_loop_stops_when_iteration_budget_exceeded(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, name="budget_agent", budget={"max_iterations": 1})
        gateway = _FakeGateway([json.dumps({"action": "ANALYZE", "summary": "thinking"})])
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "FAILED"
        assert result.reason == "BUDGET_EXCEEDED"
        events = _service(app, "agent_event_service", AgentEventService)
        event_types = [
            item.event_type for item in await events.list_after(ctx["instance"].instance_id)
        ]
        assert "BUDGET_EXCEEDED" in event_types


async def test_loop_emits_progress_and_returns_user_question(tmp_path: Path) -> None:
    """ANALYZE 产生进度事件；REQUEST_USER_INPUT 进入等待态并带回问题文本。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, name="progress_agent")
        gateway = _FakeGateway(
            [
                json.dumps({"action": "ANALYZE", "summary": "先看一下项目结构"}),
                json.dumps(
                    {
                        "action": "REQUEST_USER_INPUT",
                        "question": "你想让我总结哪个目录？",
                    }
                ),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "WAITING_INPUT", result
        assert result.reason == "AGENT_REQUESTED_USER_INPUT"
        assert result.detail == "你想让我总结哪个目录？"

        events = _service(app, "agent_event_service", AgentEventService)
        progress = [
            item
            for item in await events.list_after(ctx["instance"].instance_id)
            if item.event_type == "AGENT_PROGRESS"
        ]
        assert [item.payload["text"] for item in progress] == ["先看一下项目结构"]


async def test_loop_recovers_when_complete_leaves_steps_pending(tmp_path: Path) -> None:
    """计划未完成就宣布完成时回灌剩余步骤，而不是直接判定 INCOMPLETE_PLAN。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path)
        gateway = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "CREATE_PLAN",
                        "objective": "读取两个脚本",
                        "steps": [
                            {"type": "TOOL_EXECUTION", "description": "读取 player.gd"},
                            {"type": "TOOL_EXECUTION", "description": "再次读取 player.gd"},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "src/player.gd"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "done"}),
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "src/player.gd"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "done"}),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        assert result.iterations == 5
        feedback = "\n".join(
            message.text() for message in gateway.requests[3].messages if message.role == "USER"
        )
        assert "任务尚未完成" in feedback
        assert "第 2 步" in feedback

        executions = _service(app, "agent_execution_service", AgentExecutionService)
        execution = await executions.latest_for_instance(ctx["instance"].instance_id)
        assert execution is not None
        planning = _service(app, "agent_planning_service", PlanningService)
        plans = await planning.list_plans(execution.execution_id)
        assert plans[0].status == "COMPLETED"
        assert [step.status for step in plans[0].steps] == ["COMPLETED", "COMPLETED"]


async def test_loop_restores_pending_plan_steps_after_interruption(tmp_path: Path) -> None:
    """中断后恢复执行时，把计划剩余步骤补回模型上下文。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, name="restore_agent")
        first = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "CREATE_PLAN",
                        "objective": "读取两个脚本",
                        "steps": [
                            {"type": "TOOL_EXECUTION", "description": "读取 player.gd"},
                            {"type": "TOOL_EXECUTION", "description": "再次读取 player.gd"},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "src/player.gd"},
                    }
                ),
                json.dumps({"action": "REQUEST_USER_INPUT", "question": "还需要继续吗？"}),
            ]
        )
        paused = await _loop(app, first).run(ctx["instance"].instance_id)
        assert paused.status == "WAITING_INPUT", paused

        executions = _service(app, "agent_execution_service", AgentExecutionService)
        planning = _service(app, "agent_planning_service", PlanningService)
        first_execution = await executions.latest_for_instance(ctx["instance"].instance_id)
        assert first_execution is not None
        first_plans = await planning.list_plans(first_execution.execution_id)
        assert len(first_plans) == 1
        plan_id = first_plans[0].plan_id

        lifecycle = _service(app, "agent_lifecycle_service", AgentLifecycleService)
        await lifecycle.transition(ctx["instance"].instance_id, "RUNNING")

        second = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "src/player.gd"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "done"}),
            ]
        )
        resumed = await _loop(app, second).run(ctx["instance"].instance_id)

        assert resumed.status == "COMPLETED", resumed
        restored_text = "\n".join(message.text() for message in second.requests[0].messages)
        assert "上次执行因等待审批或断点而中断" in restored_text
        assert "第 2 步" in restored_text

        # 计划已接续到新的 Execution：归属迁移、步骤继续推进、旧 Execution 不再持有计划。
        second_plans = await planning.list_plans(resumed.execution_id)
        assert [item.plan_id for item in second_plans] == [plan_id]
        assert second_plans[0].status == "COMPLETED"
        assert [step.status for step in second_plans[0].steps] == ["COMPLETED", "COMPLETED"]
        assert await planning.list_plans(first_execution.execution_id) == []

        events = _service(app, "agent_event_service", AgentEventService)
        adopted = [
            event
            for event in await events.list_for_execution(resumed.execution_id)
            if event.event_type == "PLAN_UPDATED"
            and (event.payload or {}).get("adopted_from_execution_id")
            == first_execution.execution_id
        ]
        assert adopted


async def test_adopt_supersedes_stale_plan_when_target_has_own_plan(tmp_path: Path) -> None:
    """目标 Execution 已有计划时不迁移，并把其它分支的活动计划收口。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, name="adopt_guard_agent")
        first = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "CREATE_PLAN",
                        "objective": "旧计划",
                        "steps": [{"type": "TOOL_EXECUTION", "description": "读取 player.gd"}],
                    }
                ),
                json.dumps({"action": "REQUEST_USER_INPUT", "question": "继续吗？"}),
            ]
        )
        paused = await _loop(app, first).run(ctx["instance"].instance_id)
        assert paused.status == "WAITING_INPUT", paused

        instance_id = ctx["instance"].instance_id
        executions = _service(app, "agent_execution_service", AgentExecutionService)
        planning = _service(app, "agent_planning_service", PlanningService)
        instances = _service(app, "agent_instance_service", AgentInstanceService)
        old_execution = await executions.latest_for_instance(instance_id)
        assert old_execution is not None
        old_plan = (await planning.list_plans(old_execution.execution_id))[0]

        instance = await instances.get(instance_id)
        new_execution = await executions.start_execution(instance)
        new_plan = await planning.create_plan(
            instance_id=instance_id,
            execution_id=new_execution.execution_id,
            objective="新计划",
            steps=[{"type": "TOOL_EXECUTION", "description": "读取 player.gd"}],
        )

        adopted = await planning.adopt_active_plan(instance_id, new_execution.execution_id)

        assert adopted is not None
        assert adopted.plan_id == new_plan.plan_id
        stale = await planning.get_plan(old_plan.plan_id)
        assert stale.status == "SUPERSEDED"
        assert stale.steps[0].status == "SKIPPED"


async def test_adopt_active_plan_is_idempotent_under_concurrency(tmp_path: Path) -> None:
    """并发恢复对同一目标 Execution 接续计划时结果一致且不报唯一约束冲突。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, name="adopt_concurrent_agent")
        first = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "CREATE_PLAN",
                        "objective": "并发接续",
                        "steps": [{"type": "TOOL_EXECUTION", "description": "读取 player.gd"}],
                    }
                ),
                json.dumps({"action": "REQUEST_USER_INPUT", "question": "继续吗？"}),
            ]
        )
        paused = await _loop(app, first).run(ctx["instance"].instance_id)
        assert paused.status == "WAITING_INPUT", paused

        instance_id = ctx["instance"].instance_id
        executions = _service(app, "agent_execution_service", AgentExecutionService)
        planning = _service(app, "agent_planning_service", PlanningService)
        instances = _service(app, "agent_instance_service", AgentInstanceService)
        old_execution = await executions.latest_for_instance(instance_id)
        assert old_execution is not None
        plan_id = (await planning.list_plans(old_execution.execution_id))[0].plan_id

        instance = await instances.get(instance_id)
        new_execution = await executions.start_execution(instance)
        results = await asyncio.gather(
            planning.adopt_active_plan(instance_id, new_execution.execution_id),
            planning.adopt_active_plan(instance_id, new_execution.execution_id),
        )

        assert [item.plan_id for item in results if item is not None] == [plan_id, plan_id]
        plans = await planning.list_plans(new_execution.execution_id)
        assert [item.plan_id for item in plans] == [plan_id]


async def test_complete_satisfies_text_steps_without_tool_call(tmp_path: Path) -> None:
    """只分析不改文件的任务：文本型 Step 由最终回答满足，不能报 INCOMPLETE_PLAN。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        ctx = await _prepare(app, tmp_path, name="text_steps_agent")
        gateway = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "CREATE_PLAN",
                        "objective": "分析项目并给出结论",
                        "steps": [
                            {"type": "TOOL_EXECUTION", "description": "读取 player.gd"},
                            {"type": "ANALYSIS", "description": "汇总问题清单"},
                            {"type": "REPORT", "description": "输出结论"},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": "src/player.gd"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "分析完成"}),
            ]
        )
        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "COMPLETED", result
        planning = _service(app, "agent_planning_service", PlanningService)
        plans = await planning.list_plans(result.execution_id)
        assert len(plans) == 1
        assert plans[0].status == "COMPLETED"
        assert [step.status for step in plans[0].steps] == [
            "COMPLETED",
            "COMPLETED",
            "COMPLETED",
        ]


def test_plugin_argument_errors_are_recoverable_with_actionable_feedback() -> None:
    """编辑器工具的参数/路径类错误应回灌给模型纠正，而不是终止整轮。"""

    for code in (
        "TOOL_INPUT_INVALID",
        "TOOL_ARGUMENT_INVALID",
        "TOOL_EXECUTION_FAILED",
        "SCENE_UNAVAILABLE",
        "NODE_NOT_FOUND",
    ):
        assert code in _RECOVERABLE_TOOL_ERRORS

    node_feedback = _tool_failure_feedback("godot.node.get", "NODE_NOT_FOUND", "节点不存在")
    assert "godot.node.list" in node_feedback

    scene_feedback = _tool_failure_feedback("godot.scene.get", "SCENE_UNAVAILABLE", "无法加载场景")
    assert "godot.scene.list" in scene_feedback

    schema_feedback = _tool_failure_feedback(
        "file.search",
        "TOOL_INPUT_INVALID",
        "工具输入未通过 Schema 校验",
        details={"errors": ["'pattern' is a required property"]},
    )
    assert "pattern" in schema_feedback


class _TimeoutAdapter:
    """返回 TIMEOUT 的假 Adapter：模拟已派发但结果未知的写操作。"""

    name = "e13-b05-timeout"

    def supports(self, tool) -> bool:
        return tool.category == "CODE"

    async def execute(self, context: ToolDispatchContext) -> AdapterResult:
        return AdapterResult(
            status=EXECUTION_TIMEOUT,
            error_code="TOOL_EXECUTION_TIMEOUT",
            error_message="工具执行超时，外部副作用状态未知",
        )

    async def inspect(self, context: ToolDispatchContext) -> AdapterResult | None:
        return None


async def test_loop_treats_tool_timeout_as_unknown_without_retry(tmp_path: Path) -> None:
    """工具超时属于 UNKNOWN：不得按 FAILED 终止并让上层直接重跑。"""

    async with _running(tmp_path) as app:
        await _register_model(app)
        await _service(app, "tool_registry_service", ToolRegistryService).register(
            name="e13b05.write",
            category="CODE",
            description="timeout probe",
            input_schema={
                "type": "object",
                "properties": {"path": {"type": "string", "minLength": 1}},
                "required": ["path"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {"status": {"type": "string"}},
                "required": ["status"],
            },
            risk_level="R1",
            required_permissions=("project.read",),
            execution_mode="SYNC",
            timeout_seconds=10,
            idempotency_policy="NONE",
        )
        _service(app, "tool_adapter_registry", ToolAdapterRegistry).register(_TimeoutAdapter())
        ctx = await _prepare(app, tmp_path, tools=("e13b05.write",))
        gateway = _FakeGateway(
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "e13b05.write",
                        "input": {"path": "res://main.gd"},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "不应到达"}),
            ]
        )

        result = await _loop(app, gateway).run(ctx["instance"].instance_id)

        assert result.status == "UNKNOWN", result
        assert result.reason == "TOOL_EXECUTION_TIMEOUT"
        # 不得把超时当作可恢复失败继续让模型重跑。
        assert len(gateway.requests) == 1

        executions = _service(app, "agent_execution_service", AgentExecutionService)
        execution = await executions.latest_for_instance(ctx["instance"].instance_id)
        assert execution is not None
        assert execution.status == "UNKNOWN"

"""E5-P5 集成测试：聊天轮次驱动 Agent 闭环、审批弹窗数据、拒绝、额度确认与执行轨迹。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from bootstrap.application import create_app
from config.settings import load_settings
from core.errors import ValidationFailed
from infrastructure.database.service import DatabaseService
from infrastructure.security.bootstrap import BootstrapTokenStore
from modules.access.service import ProjectAccessService
from modules.agent_runtime.loop import AgentExecutionLoop
from modules.agent_runtime.model_binding import AgentModelBindingService
from modules.agent_runtime.service import DefinitionRegistryService
from modules.approval.service import ApprovalService
from modules.chat.agent_runner import ChatAgentRunner, _simulate_write
from modules.chat.repository import ChatAgentRunRepository
from modules.chat.streaming import (
    CHAT_EVENT_APPROVAL_REQUIRED,
    CHAT_EVENT_CANCELLED,
    CHAT_EVENT_COMPLETED,
    CHAT_EVENT_DELTA,
    CHAT_EVENT_FAILED,
    CHAT_EVENT_STARTED,
    CHAT_EVENT_TOOL_CALL,
)
from modules.model_gateway.registry import CapabilitySetting, ModelRegistryService
from modules.model_gateway.routing import ModelRoutingService
from modules.model_gateway.schemas import ModelResponse, ModelUsage
from modules.tool.policy_sensitive import SensitivePolicy
from modules.tool.text_resource import validate_godot_text

MODEL_KEY = "p5-agent-model"
MODEL_CAPABILITIES = ("TEXT_INPUT", "TEXT_OUTPUT", "TOOL_CALLING", "STRUCTURED_OUTPUT")
SCRIPT_PATH = "scripts/demo.gd"
SCRIPT_BODY = 'extends Node\n\n\nfunc _ready():\n\tprint("hello")\n'


class _ScriptedGateway:
    def __init__(self, script: list[Any], usage: ModelUsage | None = None) -> None:
        self.script = list(script)
        self.usage = usage
        self.requests: list[Any] = []

    async def generate(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        if not self.script:
            raise AssertionError("脚本已用尽")
        item = self.script.pop(0)
        return ModelResponse(
            request_id=f"mreq_{len(self.requests)}",
            provider_id="mpr_fake",
            model_id="mdl_fake",
            status="SUCCEEDED",
            content=item,
            finish_reason="STOP",
            usage=self.usage,
        )


@asynccontextmanager
async def _running(tmp_path: Path, **overrides: Any):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'p5.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
        **overrides,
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


async def _auth(app, client) -> tuple[dict[str, str], str, str]:
    bootstrap = app.state.services.get("bootstrap_token", BootstrapTokenStore).token
    registered = await client.post(
        "/api/v1/clients",
        json={"client_type": "admin", "client_name": "p5 admin"},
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
    issued_body = issued.json()
    return (
        _bearer(issued_body["session_token"]),
        body["client_id"],
        issued_body["session"]["session_id"],
    )


async def _register_model(app, *, input_price=None, output_price=None) -> None:
    registry = app.state.services.get("model_registry_service", ModelRegistryService)
    provider = await registry.register_provider(name="p5-provider", provider_type="OPENAI")
    await registry.register_model(
        provider_id=provider.provider_id,
        model_key=MODEL_KEY,
        display_name="P5 Agent Model",
        context_window=16000,
        max_output_tokens=1024,
        capabilities={
            name: CapabilitySetting(support_status="SUPPORTED", evidence_source="test-fixture")
            for name in MODEL_CAPABILITIES
        },
        input_price=input_price,
        output_price=output_price,
    )


async def _project(client, headers, tmp_path: Path) -> tuple[str, Path]:
    root = tmp_path / "p5_project"
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    (root / SCRIPT_PATH).write_text("extends Node\n", encoding="utf-8")
    created = await client.post(
        "/api/v1/projects",
        json={"project_root": str(root), "name": "P5 Project"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["project_id"], root


async def _session(client, headers, project_id: str) -> str:
    created = await client.post(
        "/api/v1/chat/sessions",
        json={"project_id": project_id, "model": MODEL_KEY, "title": "p5"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    return created.json()["session_id"]


async def _grant(app, project_id: str, auth_session_id: str, client_id: str) -> None:
    access = app.state.services.get("project_access_service", ProjectAccessService)
    await access.grant(
        project_id=project_id,
        session_id=auth_session_id,
        client_id=client_id,
        access_level="editor",
        granted_by="owner_p5",
    )


def _install_gateway(app, script: list[Any], usage: ModelUsage | None = None) -> _ScriptedGateway:
    services = app.state.services
    loop = services.get("agent_execution_loop", AgentExecutionLoop)
    gateway = _ScriptedGateway(script, usage=usage)
    loop._models = AgentModelBindingService(
        definitions=services.get("agent_definition_registry_service", DefinitionRegistryService),
        routing=services.get("model_routing_service", ModelRoutingService),
        gateway=gateway,
        registry=services.get("model_registry_service", ModelRegistryService),
    )
    return gateway


def _fresh_runner(app) -> ChatAgentRunner:
    """构造一个不含任何进程内状态的 Runner，用于验证会话映射来自数据库。"""

    services = app.state.services
    return ChatAgentRunner(
        chat=services.get("chat_service"),
        projects=services.get("project_registry_service"),
        tasks=services.get("task_service"),
        attempts=services.get("task_attempt_service"),
        generic=services.get("generic_agent_service"),
        instances=services.get("agent_instance_service"),
        lifecycle=services.get("agent_lifecycle_service"),
        executions=services.get("agent_execution_service"),
        loop=services.get("agent_execution_loop"),
        events=services.get("agent_event_service"),
        checkpoints=services.get("agent_checkpoint_service"),
        tools=services.get("agent_tool_binding_service"),
        approvals=services.get("tool_approval_gate"),
        approval_service=services.get("approval_service"),
        changesets=services.get("changeset_service"),
        database=services.get("database", DatabaseService),
    )


def _parse_sse(text: str) -> list[dict]:
    events: list[dict] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
    return events


async def _wait_pending_approval(app, project_id: str, timeout: float = 10.0):
    approvals = app.state.services.get("approval_service", ApprovalService)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        page = await approvals.list(project_id=project_id, status="PENDING", limit=50)
        if page["items"]:
            return page["items"][0]
        await asyncio.sleep(0.05)
    raise AssertionError("未等到待审批单")


def _write_action() -> str:
    return json.dumps(
        {
            "action": "EXECUTE_TOOL",
            "tool": "file.write",
            "input": {"path": SCRIPT_PATH, "content": SCRIPT_BODY},
        }
    )


async def _run_with_decision(app, client, headers, session_id, project_id, decision, script):
    _install_gateway(app, script)
    task = asyncio.create_task(
        client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "把 demo.gd 改写为可运行脚本",
                "client_message_id": f"cm-{decision}",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )
    )
    approval = await _wait_pending_approval(app, project_id)
    decision_response = await client.post(
        f"/api/v1/chat/sessions/{session_id}/approvals/{approval.approval_id}",
        json={"decision": decision},
        headers=headers,
    )
    assert decision_response.status_code == 200, decision_response.text
    response = await task
    assert response.status_code == 200, response.text
    return approval, _parse_sse(response.text)


async def test_agent_write_closed_loop_with_diff_approval(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        approval, events = await _run_with_decision(
            app,
            client,
            headers,
            session_id,
            project_id,
            "APPROVE_ONCE",
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": SCRIPT_PATH},
                    }
                ),
                _write_action(),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已更新 demo.gd"}),
            ],
        )

        types = [item["type"] for item in events]
        assert types[0] == CHAT_EVENT_STARTED
        assert types[-1] == CHAT_EVENT_COMPLETED
        assert CHAT_EVENT_TOOL_CALL in types
        approval_event = next(
            item for item in events if item["type"] == CHAT_EVENT_APPROVAL_REQUIRED
        )
        payload = approval_event["payload"]
        assert payload["kind"] == "changeset"
        assert payload["approval_id"] == approval.approval_id
        assert payload["target_path"] == SCRIPT_PATH
        assert payload.get("diff_preview")
        assert payload["sensitive"] is False
        assert payload["options"] == ["APPROVE_ONCE", "APPROVE_SESSION", "REJECT"]
        assert approval.target_type == "CHANGESET_HASH"

        assert (root / SCRIPT_PATH).read_text(encoding="utf-8") == SCRIPT_BODY

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assistant = history.json()["items"][-1]
        assert assistant["role"] == "assistant"
        assert assistant["status"] == "COMPLETED"
        assert "已更新 demo.gd" in assistant["content"]
        assert "→ 调用工具" not in assistant["content"]
        assert assistant["tool_calls"]

        runs = await client.get(f"/api/v1/chat/sessions/{session_id}/runs", headers=headers)
        assert runs.status_code == 200, runs.text
        body = runs.json()
        assert body["total"] == 1
        assert body["items"][0]["status"] == "COMPLETED"
        assert body["items"][0]["events"]


async def test_agent_delete_closed_loop_with_changeset_approval(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        approval, events = await _run_with_decision(
            app,
            client,
            headers,
            session_id,
            project_id,
            "APPROVE_ONCE",
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.delete",
                        "input": {"path": SCRIPT_PATH},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已删除 demo.gd"}),
            ],
        )

        assert approval.target_type == "CHANGESET_HASH"
        approval_event = next(
            item for item in events if item["type"] == CHAT_EVENT_APPROVAL_REQUIRED
        )
        payload = approval_event["payload"]
        assert payload["kind"] == "changeset"
        assert payload["approval_id"] == approval.approval_id
        assert payload["target_path"] == SCRIPT_PATH
        assert "将删除文件" in payload["diff_preview"]
        assert events[-1]["type"] == CHAT_EVENT_COMPLETED
        assert not (root / SCRIPT_PATH).exists()


async def test_agent_delete_missing_file_is_fed_back_to_model(tmp_path: Path) -> None:
    """删除不存在的文件属于可纠正错误：回灌给模型，而不是中断整轮。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        gateway = _install_gateway(
            app,
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.delete",
                        "input": {"path": "scripts/missing.gd"},
                    }
                ),
                json.dumps(
                    {"action": "COMPLETE_EXECUTION", "summary": "目标文件不存在，已停止删除"}
                ),
            ],
        )
        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "删除 missing.gd",
                "client_message_id": "cm-delete-missing",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )

        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[-1]["type"] == CHAT_EVENT_COMPLETED
        assert len(gateway.requests) == 2
        feedback = "\n".join(
            message.text() for message in gateway.requests[1].messages if message.role == "USER"
        )
        assert "目标文件不存在" in feedback


async def test_agent_create_existing_file_is_fed_back_before_approval(tmp_path: Path) -> None:
    """file.create 命中已存在文件属于可纠正错误：直接回灌，不生成无意义的审批。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        gateway = _install_gateway(
            app,
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.create",
                        "input": {"path": SCRIPT_PATH, "content": "extends Node\n"},
                    }
                ),
                json.dumps(
                    {"action": "COMPLETE_EXECUTION", "summary": "文件已存在，改用 file.patch"}
                ),
            ],
        )
        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "创建 demo.gd",
                "client_message_id": "cm-create-existing",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )

        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[-1]["type"] == CHAT_EVENT_COMPLETED
        assert all(item["type"] != CHAT_EVENT_APPROVAL_REQUIRED for item in events)
        assert len(gateway.requests) == 2
        feedback = "\n".join(
            message.text() for message in gateway.requests[1].messages if message.role == "USER"
        )
        assert "已存在" in feedback


async def test_agent_delete_missing_file_fails_after_repeated_attempts(tmp_path: Path) -> None:
    """模型连续多次提交不存在的删除目标时，才以可读错误终止整轮。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        _install_gateway(
            app,
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.delete",
                        "input": {"path": "scripts/missing.gd"},
                    }
                )
            ]
            * 3,
        )
        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "删除 missing.gd",
                "client_message_id": "cm-delete-missing",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )

        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[-1]["type"] == CHAT_EVENT_FAILED
        assert "目标文件不存在" in events[-1]["payload"]["message"]


async def test_agent_write_auto_approves_in_balanced_mode(tmp_path: Path) -> None:
    """balanced 模式下普通写入自动放行，必须继续执行而不是按“用户拒绝”终止。"""

    async with _running(tmp_path, agent_approval_mode="balanced") as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        _install_gateway(
            app,
            [
                _write_action(),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已更新 demo.gd"}),
            ],
        )
        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "把 demo.gd 改写为可运行脚本",
                "client_message_id": "cm-auto",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[-1]["type"] == CHAT_EVENT_COMPLETED
        assert (root / SCRIPT_PATH).read_text(encoding="utf-8") == SCRIPT_BODY

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assistant = history.json()["items"][-1]
        assert assistant["status"] == "COMPLETED"
        assert "已更新 demo.gd" in assistant["content"]
        assert "已按用户决定停止" not in assistant["content"]


async def test_agent_approve_session_grants_followup_writes(tmp_path: Path) -> None:
    """APPROVE_SESSION 之后同类写入应自动放行，不应再次弹出审批。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        second_path = "scripts/bobber.gd"
        second_action = json.dumps(
            {
                "action": "EXECUTE_TOOL",
                "tool": "file.write",
                "input": {"path": second_path, "content": SCRIPT_BODY},
            }
        )
        _install_gateway(
            app,
            [
                _write_action(),
                second_action,
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已更新两个脚本"}),
            ],
        )
        task = asyncio.create_task(
            client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "把两个脚本都改写为可运行脚本",
                    "client_message_id": "cm-approve-session",
                    "agent": True,
                    "budget": {"max_tokens": 100000},
                },
                headers=headers,
                timeout=30.0,
            )
        )
        approval = await _wait_pending_approval(app, project_id)
        decided = await client.post(
            f"/api/v1/chat/sessions/{session_id}/approvals/{approval.approval_id}",
            json={"decision": "APPROVE_SESSION"},
            headers=headers,
        )
        assert decided.status_code == 200, decided.text
        assert decided.json()["grants"]

        response = await task
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        assert events[-1]["type"] == CHAT_EVENT_COMPLETED
        approved = [
            item
            for item in events
            if item["type"] == CHAT_EVENT_TOOL_CALL and item["payload"].get("phase") == "approved"
        ]
        assert any(item["payload"].get("auto") for item in approved)

        assert (root / SCRIPT_PATH).read_text(encoding="utf-8") == SCRIPT_BODY
        assert (root / second_path).read_text(encoding="utf-8") == SCRIPT_BODY


async def test_agent_reject_keeps_file_untouched(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        _, events = await _run_with_decision(
            app,
            client,
            headers,
            session_id,
            project_id,
            "REJECT",
            [
                _write_action(),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "未执行"}),
            ],
        )

        assert (root / SCRIPT_PATH).read_text(encoding="utf-8") == "extends Node\n"
        rejected = [
            item
            for item in events
            if item["type"] == CHAT_EVENT_TOOL_CALL and item["payload"].get("phase") == "rejected"
        ]
        assert rejected
        cancelled = next(item for item in events if item["type"] == CHAT_EVENT_CANCELLED)
        assert cancelled["payload"]["error_code"] == "APPROVAL_REJECTED"
        assert "停止" in cancelled["payload"]["message"]


async def test_agent_cancel_stops_without_writing(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)
        _install_gateway(app, [_write_action()])

        task = asyncio.create_task(
            client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "改写 demo.gd",
                    "client_message_id": "cm-cancel",
                    "agent": True,
                    "budget": {"max_tokens": 100000},
                },
                headers=headers,
                timeout=30.0,
            )
        )
        await _wait_pending_approval(app, project_id)
        cancelled = await client.post(f"/api/v1/chat/sessions/{session_id}/cancel", headers=headers)
        assert cancelled.status_code == 200, cancelled.text
        response = await task
        events = _parse_sse(response.text)
        types = [item["type"] for item in events]
        assert CHAT_EVENT_CANCELLED in types
        assert (root / SCRIPT_PATH).read_text(encoding="utf-8") == "extends Node\n"


async def test_agent_resume_noop_without_pending_approval(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        response = await client.post(f"/api/v1/chat/sessions/{session_id}/resume", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["resumed"] is False


async def test_agent_runs_without_budget_confirmation(tmp_path: Path) -> None:
    """token 预算已取消：不填额度也应能直接进入 Agent 执行。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={"content": "改点东西", "agent": True},
            headers=headers,
        )
        assert response.status_code == 200, response.text
        assert "BUDGET_NOT_SET" not in response.text


async def test_agent_max_cost_interrupts_execution(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app, input_price="1", output_price="1")
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)

        gateway = _install_gateway(
            app,
            [
                json.dumps(
                    {
                        "action": "EXECUTE_TOOL",
                        "tool": "file.read",
                        "input": {"path": SCRIPT_PATH},
                    }
                ),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "不应执行到这里"}),
            ],
            usage=ModelUsage(input_tokens=1000, output_tokens=0),
        )
        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "读一下文件然后收尾",
                "client_message_id": "cm-cost",
                "agent": True,
                "budget": {"max_tokens": 100000, "max_cost": 0.0005},
            },
            headers=headers,
            timeout=30.0,
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        failed = next(item for item in events if item["type"] == CHAT_EVENT_CANCELLED)
        assert failed["payload"]["error_code"] == "BUDGET_EXCEEDED"
        # 费用在首次模型调用后即超限，循环不应继续第二次调用。
        assert len(gateway.requests) == 1

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assistant = history.json()["items"][-1]
        assert assistant["status"] == "CANCELLED"
        assert assistant["error_code"] == "BUDGET_EXCEEDED"
        assert assistant["usage"]["estimated_cost"] > 0


async def test_agent_usage_accumulates_across_approval_resume(tmp_path: Path) -> None:
    """审批导致一个回合拆成多次执行时，用量必须累计而不是只保留最后一次。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)
        _install_gateway(
            app,
            [
                _write_action(),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已更新 demo.gd"}),
            ],
            usage=ModelUsage(input_tokens=1000, output_tokens=10),
        )

        task = asyncio.create_task(
            client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "把 demo.gd 改写为可运行脚本",
                    "client_message_id": "cm-usage",
                    "agent": True,
                    "budget": {"max_tokens": 100000},
                },
                headers=headers,
                timeout=30.0,
            )
        )
        approval = await _wait_pending_approval(app, project_id)
        decided = await client.post(
            f"/api/v1/chat/sessions/{session_id}/approvals/{approval.approval_id}",
            json={"decision": "APPROVE_ONCE"},
            headers=headers,
        )
        assert decided.status_code == 200, decided.text
        response = await task
        assert response.status_code == 200, response.text
        assert _parse_sse(response.text)[-1]["type"] == CHAT_EVENT_COMPLETED

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assistant = history.json()["items"][-1]
        # 审批前/后各一次模型调用，每次 1000 输入 + 10 输出。
        assert assistant["usage"]["input_tokens"] == 2000
        assert assistant["usage"]["total_tokens"] == 2020


async def test_resume_returns_pending_approval(tmp_path: Path) -> None:
    """断线重连后 /resume 应把未决审批重新推给前端，而不是直接报失败。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, root = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)
        _install_gateway(
            app,
            [
                _write_action(),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已更新 demo.gd"}),
            ],
        )

        task = asyncio.create_task(
            client.post(
                f"/api/v1/chat/sessions/{session_id}/messages",
                json={
                    "content": "把 demo.gd 改写为可运行脚本",
                    "client_message_id": "cm-resume",
                    "agent": True,
                    "budget": {"max_tokens": 100000},
                },
                headers=headers,
                timeout=30.0,
            )
        )
        approval = await _wait_pending_approval(app, project_id)
        body: dict[str, Any] = {}
        for _ in range(60):
            resumed = await client.post(
                f"/api/v1/chat/sessions/{session_id}/resume",
                headers=headers,
            )
            assert resumed.status_code == 200, resumed.text
            body = resumed.json()
            if body.get("resumed"):
                break
            await asyncio.sleep(0.05)
        assert body["resumed"] is True
        assert body["status"] == "WAITING_APPROVAL"
        assert body["approval"]["approval_id"] == approval.approval_id
        assert body["approval"]["tool_name"] == "file.write"

        decided = await client.post(
            f"/api/v1/chat/sessions/{session_id}/approvals/{approval.approval_id}",
            json={"decision": "APPROVE_ONCE"},
            headers=headers,
        )
        assert decided.status_code == 200, decided.text
        response = await task
        assert response.status_code == 200, response.text
        assert _parse_sse(response.text)[-1]["type"] == CHAT_EVENT_COMPLETED
        assert (root / SCRIPT_PATH).read_text(encoding="utf-8") == SCRIPT_BODY


async def test_agent_run_mapping_persisted_for_cold_runner(tmp_path: Path) -> None:
    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)
        _install_gateway(
            app,
            [json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已完成"})],
        )

        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "直接收尾",
                "client_message_id": "cm-persist",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )
        assert response.status_code == 200, response.text

        runs = await client.get(f"/api/v1/chat/sessions/{session_id}/runs", headers=headers)
        body = runs.json()
        assert body["total"] == 1
        instance_id = body["items"][0]["instance_id"]

        database = app.state.services.get("database", DatabaseService)
        async with database.session() as session:
            links = await ChatAgentRunRepository(session).list_for_session(session_id)
        assert len(links) == 1
        assert links[0].instance_id == instance_id

        # 全新 Runner 没有进程内映射，状态必须来自数据库。
        cold = _fresh_runner(app)
        result = await cold.resume(session_id, project_id=project_id)
        assert result["resumed"] is False
        assert result["status"] == "COMPLETED"

        cold_runs = await cold.list_runs(session_id, project_id=project_id)
        assert [item["instance_id"] for item in cold_runs] == [instance_id]


def test_simulate_write_marks_delete_operation(tmp_path: Path) -> None:
    target = tmp_path / "scripts" / "old.gd"
    target.parent.mkdir()
    target.write_text("extends Node\n", encoding="utf-8")

    change = _simulate_write(
        "file.delete", {"path": "res://scripts/old.gd"}, tmp_path, SensitivePolicy()
    )

    assert change["relative_path"] == "scripts/old.gd"
    assert change["operation"] == "DELETE"
    assert change["previous"] == "extends Node\n"
    assert change["content"] == ""


def test_simulate_write_delete_missing_file_marks_not_exists(tmp_path: Path) -> None:
    change = _simulate_write(
        "file.delete", {"path": "res://scripts/missing.gd"}, tmp_path, SensitivePolicy()
    )

    assert change["operation"] == "DELETE"
    assert change["exists"] is False
    assert change["previous"] is None
    assert change["old_sha256"] is None


def test_simulate_write_delete_large_file_only_previews_head(tmp_path: Path) -> None:
    target = tmp_path / "assets" / "big.bin"
    target.parent.mkdir()
    payload = b"x" * (300 * 1024)
    target.write_bytes(payload)

    change = _simulate_write(
        "file.delete", {"path": "res://assets/big.bin"}, tmp_path, SensitivePolicy()
    )

    assert change["exists"] is True
    assert len(change["previous"]) == 256 * 1024
    assert change["old_sha256"] == hashlib.sha256(payload).hexdigest()
    assert "仅展示前 256 KB" in change["diff"]


def test_simulate_write_patch_mismatch_raises(tmp_path: Path) -> None:
    target = tmp_path / "scripts" / "player.gd"
    target.parent.mkdir()
    target.write_text("extends Node\n", encoding="utf-8")

    with pytest.raises(ValidationFailed) as caught:
        _simulate_write(
            "file.patch",
            {"path": "res://scripts/player.gd", "old_text": "extends Node2D", "new_text": "x"},
            tmp_path,
            SensitivePolicy(),
        )

    assert "补丁未匹配" in caught.value.message


def test_simulate_write_patch_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ValidationFailed) as caught:
        _simulate_write(
            "file.patch",
            {"path": "res://scripts/missing.gd", "old_text": "a", "new_text": "b"},
            tmp_path,
            SensitivePolicy(),
        )

    assert "不存在" in caught.value.message


def test_godot_text_validation_detects_unbalanced_blocks() -> None:
    assert validate_godot_text("extends Node\n\nfunc _ready():\n\tpass\n") is None
    assert validate_godot_text("extends Node\nfunc _ready(:\n\tpass\n") is not None
    assert validate_godot_text('var text = "未闭合\n') is not None
    assert validate_godot_text('var text = "闭合并转义 \\" ok"\n') is None
    # 场景文件：节点头缺闭合方括号时必须被识别（编辑器会持续报 Unexpected end of file）。
    valid_scene = '[gd_scene format=3]\n\n[node name="Main" type="Node2D"]\n'
    broken_scene = '[gd_scene format=3]\n\n[node name="Main" type="Node2D" groups=["b"]\n'
    assert validate_godot_text(valid_scene) is None
    assert validate_godot_text(broken_scene) is not None


async def test_agent_progress_streams_and_user_input_is_not_failure(tmp_path: Path) -> None:
    """进度文本只进执行轨迹，不混进回答气泡；模型追问以正常结束收尾。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)
        _install_gateway(
            app,
            [
                json.dumps({"action": "ANALYZE", "summary": "我先看一下项目结构"}),
                json.dumps(
                    {
                        "action": "REQUEST_USER_INPUT",
                        "question": "你想让我总结哪个目录？",
                    }
                ),
            ],
        )

        response = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "总结一下",
                "client_message_id": "cm-input-required",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )
        assert response.status_code == 200, response.text
        events = _parse_sse(response.text)
        types = [item["type"] for item in events]

        assert types[0] == CHAT_EVENT_STARTED
        assert CHAT_EVENT_FAILED not in types
        assert types[-1] == CHAT_EVENT_COMPLETED

        deltas = "".join(
            item["payload"]["delta"] for item in events if item["type"] == CHAT_EVENT_DELTA
        )
        # 过程提示（ANALYZE 的 summary）不应拼进回答气泡。
        assert "我先看一下项目结构" not in deltas
        assert "你想让我总结哪个目录？" in deltas

        history = await client.get(f"/api/v1/chat/sessions/{session_id}/messages", headers=headers)
        assistant = history.json()["items"][-1]
        assert assistant["status"] == "COMPLETED"
        assert assistant["error_code"] is None
        assert "你想让我总结哪个目录？" in assistant["content"]
        assert "我先看一下项目结构" not in assistant["content"]


async def test_agent_reuses_previous_question_in_next_turn(tmp_path: Path) -> None:
    """上一轮追问与原始任务要带入下一轮上下文，避免模型丢失对话。"""

    async with _running(tmp_path) as (app, client):
        await _register_model(app)
        headers, client_id, auth_session_id = await _auth(app, client)
        project_id, _ = await _project(client, headers, tmp_path)
        session_id = await _session(client, headers, project_id)
        await _grant(app, project_id, auth_session_id, client_id)
        gateway = _install_gateway(
            app,
            [
                json.dumps({"action": "REQUEST_USER_INPUT", "question": "要改哪个文件？"}),
                json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已继续"}),
            ],
        )

        first = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "帮我改一下",
                "client_message_id": "cm-q-1",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )
        assert first.status_code == 200, first.text
        first_events = _parse_sse(first.text)
        deltas = "".join(
            item["payload"]["delta"] for item in first_events if item["type"] == CHAT_EVENT_DELTA
        )
        assert "要改哪个文件？" in deltas

        second = await client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "改 scripts/demo.gd",
                "client_message_id": "cm-q-2",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=30.0,
        )
        assert second.status_code == 200, second.text

        assert len(gateway.requests) >= 2
        context_text = gateway.requests[1].messages[0].text()
        assert "帮我改一下" in context_text
        assert "要改哪个文件？" in context_text
        assert "改 scripts/demo.gd" in context_text

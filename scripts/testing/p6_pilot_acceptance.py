"""P6 试点验收：在真实试点项目根上完成一次流式对话与一次经审批的文件改动。

验收链路：
1. 创建 Project（project_root 指向试点项目）；
2. 非 Agent 对话：POST 消息 → SSE 增量 → usage → completed；
3. Agent 对话：读取项目文件 → 提出改动 → 审批弹窗数据 → 批准 → 写入试点项目 → 汇报；
4. 校验落盘内容并清理验收文件，输出 JSON 与可读日志。

当前环境未配置 DEEPSEEK_API_KEY，模型调用使用确定性网关桩替代真实 DeepSeek；
真实模型链路需按使用说明配置密钥后复验。其余环节（对话域、Agent 闭环、
审批、沙箱写文件）均走真实后端代码路径。

用法（在仓库根目录）：

    apps\\backend\\.venv\\Scripts\\python.exe scripts\\testing\\p6_pilot_acceptance.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
BACKEND_SRC = ROOT / "apps" / "backend" / "src"
if str(BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(BACKEND_SRC))

from bootstrap.application import create_app  # noqa: E402
from config.settings import load_settings  # noqa: E402
from infrastructure.security.bootstrap import BootstrapTokenStore  # noqa: E402
from modules.agent_runtime.loop import AgentExecutionLoop  # noqa: E402
from modules.agent_runtime.model_binding import AgentModelBindingService  # noqa: E402
from modules.agent_runtime.service import DefinitionRegistryService  # noqa: E402
from modules.approval.service import ApprovalService  # noqa: E402
from modules.chat.service import ChatService  # noqa: E402
from modules.chat.streaming import (  # noqa: E402
    CHAT_EVENT_APPROVAL_REQUIRED,
    CHAT_EVENT_COMPLETED,
    CHAT_EVENT_DELTA,
    CHAT_EVENT_STARTED,
    CHAT_EVENT_TOOL_CALL,
    CHAT_EVENT_USAGE,
)
from modules.model_gateway.registry import CapabilitySetting, ModelRegistryService  # noqa: E402
from modules.model_gateway.routing import ModelRoutingService  # noqa: E402
from modules.model_gateway.schemas import (  # noqa: E402
    FINISH_STOP,
    STREAM_COMPLETED,
    STREAM_CONTENT_DELTA,
    STREAM_STARTED,
    STREAM_USAGE_UPDATE,
    ModelResponse,
    ModelUsage,
    StreamEvent,
)

DEFAULT_PROJECT = Path("D:/fishing_godot/fishing-game")
ACCEPTANCE_FILE = "p6_acceptance_demo.gd"
SCRIPT_BODY = 'extends Node\n\n\nfunc _ready():\n\tprint("p6 acceptance")\n'
MODEL_KEY = "p6-acceptance-model"
MODEL_CAPABILITIES = ("TEXT_INPUT", "TEXT_OUTPUT", "TOOL_CALLING", "STRUCTURED_OUTPUT")


class _StreamGateway:
    """非 Agent 对话的确定性流式网关桩。"""

    def __init__(self, chunks: tuple[str, ...]) -> None:
        self.chunks = chunks
        self.requests: list[Any] = []

    async def stream(self, request: Any) -> AsyncIterator[StreamEvent]:
        self.requests.append(request)
        yield StreamEvent(type=STREAM_STARTED, request_id="p6_stream")
        for chunk in self.chunks:
            yield StreamEvent(
                type=STREAM_CONTENT_DELTA, request_id="p6_stream", content_delta=chunk
            )
        usage = ModelUsage(input_tokens=12, output_tokens=18, total_tokens=30)
        yield StreamEvent(type=STREAM_USAGE_UPDATE, request_id="p6_stream", usage=usage)
        yield StreamEvent(
            type=STREAM_COMPLETED,
            request_id="p6_stream",
            usage=usage,
            finish_reason=FINISH_STOP,
        )


class _ScriptedGateway:
    """Agent 闭环的脚本化网关桩：按顺序返回动作 JSON。"""

    def __init__(self, script: list[str]) -> None:
        self.script = list(script)
        self.requests: list[Any] = []

    async def generate(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        item = self.script.pop(0)
        return ModelResponse(
            request_id=f"p6_mreq_{len(self.requests)}",
            provider_id="mpr_p6",
            model_id="mdl_p6",
            status="SUCCEEDED",
            content=item,
            finish_reason="STOP",
        )


class _Recorder:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def record(self, step: str, detail: str) -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {step}: {detail}"
        self.lines.append(line)
        print(line, flush=True)

    def dump(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _proof(secret: str, challenge_id: str, challenge: str) -> str:
    digest = hmac.new(
        secret.encode(), f"{challenge_id}.{challenge}".encode(), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _parse_sse(text: str) -> list[dict]:
    events: list[dict] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        for line in block.splitlines():
            if line.startswith("data: "):
                events.append(json.loads(line[len("data: ") :]))
    return events


@asynccontextmanager
async def _running(work_dir: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(work_dir / 'p6.db').as_posix()}",
        environment="test",
        data_dir=str(work_dir),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://p6") as client:
            yield app, client


async def _authenticate(app, client) -> tuple[dict[str, str], str, str]:
    bootstrap = app.state.services.get("bootstrap_token", BootstrapTokenStore).token
    registered = await client.post(
        "/api/v1/clients",
        json={"client_type": "admin", "client_name": "p6 acceptance"},
        headers={"X-Bootstrap-Token": bootstrap},
    )
    registered.raise_for_status()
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
    verified.raise_for_status()
    issued = await client.post(
        "/api/v1/sessions", headers=_bearer(verified.json()["access_token"])
    )
    issued.raise_for_status()
    issued_body = issued.json()
    return (
        _bearer(issued_body["session_token"]),
        body["client_id"],
        issued_body["session"]["session_id"],
    )


async def _register_model(app) -> None:
    registry = app.state.services.get("model_registry_service", ModelRegistryService)
    provider = await registry.register_provider(name="p6-provider", provider_type="OPENAI")
    await registry.register_model(
        provider_id=provider.provider_id,
        model_key=MODEL_KEY,
        display_name="P6 Acceptance Model",
        context_window=16000,
        max_output_tokens=1024,
        capabilities={
            name: CapabilitySetting(support_status="SUPPORTED", evidence_source="p6-acceptance")
            for name in MODEL_CAPABILITIES
        },
    )


async def _setup_project(client, headers, project_root: Path, auth_session: str, client_id: str):
    created = await client.post(
        "/api/v1/projects",
        json={"project_root": str(project_root), "name": "P6 Pilot Acceptance"},
        headers=headers,
    )
    created.raise_for_status()
    project_id = created.json()["project_id"]
    granted = await client.post(
        "/api/v1/projects/access",
        json={
            "project_id": project_id,
            "session_id": auth_session,
            "access_level": "editor",
        },
        headers=headers,
    )
    granted.raise_for_status()
    return project_id


async def _new_session(client, headers, project_id: str) -> str:
    created = await client.post(
        "/api/v1/chat/sessions",
        json={"project_id": project_id, "model": MODEL_KEY, "title": "P6 试点验收"},
        headers=headers,
    )
    created.raise_for_status()
    return created.json()["session_id"]


async def _wait_approval(app, project_id: str, task, timeout: float = 30.0) -> dict:
    """轮询审批服务；审批恢复仍通过 HTTP 聊天接口提交，避免轮询触发限流。"""

    approvals = app.state.services.get("approval_service", ApprovalService)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if task.done():
            response = task.result()
            events = _parse_sse(response.text) if response.status_code == 200 else []
            failures = [item["payload"] for item in events if item["type"] == "chat.failed"]
            raise AssertionError(
                f"Agent 在审批前结束：HTTP {response.status_code}，"
                f"事件={[item['type'] for item in events]}，失败={failures}"
            )
        page = await approvals.list(project_id=project_id, status="PENDING", limit=20)
        if page["items"]:
            approval = page["items"][0]
            return {"approval_id": approval.approval_id, "target_type": approval.target_type}
        await asyncio.sleep(0.1)
    raise AssertionError("等待审批单超时")


async def _install_agent_gateway(app, script: list[str]) -> None:
    services = app.state.services
    loop = services.get("agent_execution_loop", AgentExecutionLoop)
    loop._models = AgentModelBindingService(
        definitions=services.get("agent_definition_registry_service", DefinitionRegistryService),
        routing=services.get("model_routing_service", ModelRoutingService),
        gateway=_ScriptedGateway(script),
    )


async def _plain_chat(app, client, headers, session_id: str, record: _Recorder) -> dict:
    chat = app.state.services.get("chat_service", ChatService)
    chat._gateway = _StreamGateway(("P6 ", "验收：", "流式对话正常。"))
    response = await client.post(
        f"/api/v1/chat/sessions/{session_id}/messages",
        json={"content": "请用一句话说明你已就绪", "client_message_id": "p6-chat-1"},
        headers=headers,
        timeout=30.0,
    )
    response.raise_for_status()
    events = _parse_sse(response.text)
    types = [item["type"] for item in events]
    assert types[0] == CHAT_EVENT_STARTED, types
    assert CHAT_EVENT_DELTA in types, types
    assert CHAT_EVENT_USAGE in types, types
    assert types[-1] == CHAT_EVENT_COMPLETED, types
    content = "".join(
        str(item["payload"].get("delta", "")) for item in events if item["type"] == CHAT_EVENT_DELTA
    )
    record.record("对话", f"事件顺序 {types}；回复={content!r}")
    return {"events": types, "content": content}


async def _agent_write(app, client, headers, session_id: str, project_id: str, record: _Recorder):
    script = [
        json.dumps(
            {"action": "EXECUTE_TOOL", "tool": "file.read", "input": {"path": "main.gd"}}
        ),
        json.dumps(
            {
                "action": "EXECUTE_TOOL",
                "tool": "file.write",
                "input": {"path": ACCEPTANCE_FILE, "content": SCRIPT_BODY},
            }
        ),
        json.dumps({"action": "COMPLETE_EXECUTION", "summary": "已在试点项目写入验收脚本"}),
    ]
    await _install_agent_gateway(app, script)
    task = asyncio.create_task(
        client.post(
            f"/api/v1/chat/sessions/{session_id}/messages",
            json={
                "content": "新建一个 p6_acceptance_demo.gd 脚本",
                "client_message_id": "p6-agent-1",
                "agent": True,
                "budget": {"max_tokens": 100000},
            },
            headers=headers,
            timeout=60.0,
        )
    )
    approval = await _wait_approval(app, project_id, task)
    record.record("审批", "收到审批单 target_type=%s" % approval["target_type"])
    decided = await client.post(
        f"/api/v1/chat/sessions/{session_id}/approvals/{approval['approval_id']}",
        json={"decision": "APPROVE_ONCE"},
        headers=headers,
    )
    decided.raise_for_status()
    response = await task
    response.raise_for_status()
    events = _parse_sse(response.text)
    types = [item["type"] for item in events]
    assert CHAT_EVENT_TOOL_CALL in types, types
    assert CHAT_EVENT_APPROVAL_REQUIRED in types, types
    assert types[-1] == CHAT_EVENT_COMPLETED, types
    approval_event = next(item for item in events if item["type"] == CHAT_EVENT_APPROVAL_REQUIRED)
    record.record(
        "工具与审批事件",
        "approval_required diff=%r options=%s"
        % (
            approval_event["payload"].get("diff_preview"),
            approval_event["payload"].get("options"),
        ),
    )
    return {"events": types, "approval": approval_event["payload"]}


async def run(project_root: Path, artifacts: Path) -> int:
    record = _Recorder()
    target = project_root / ACCEPTANCE_FILE
    work_dir = artifacts / "p6-acceptance"
    work_dir.mkdir(parents=True, exist_ok=True)
    for leftover in ("p6.db", "p6.db-wal", "p6.db-shm"):
        candidate = work_dir / leftover
        if candidate.exists():
            candidate.unlink()
    if target.exists():
        target.unlink()

    record.record("开始", f"试点项目={project_root}")
    try:
        async with _running(work_dir) as (app, client):
            await _register_model(app)
            headers, client_id, auth_session = await _authenticate(app, client)
            project_id = await _setup_project(client, headers, project_root, auth_session, client_id)
            session_id = await _new_session(client, headers, project_id)
            record.record("准备", f"project_id={project_id} session_id={session_id}")

            chat = await _plain_chat(app, client, headers, session_id, record)
            agent = await _agent_write(app, client, headers, session_id, project_id, record)

            assert target.exists(), "审批通过后验收文件未落盘"
            written = target.read_text(encoding="utf-8")
            assert written == SCRIPT_BODY, "落盘内容与审批内容不一致"
            record.record("校验", f"文件已写入 {target}，内容与审批一致（{len(written)} 字符）")

            history = await client.get(
                f"/api/v1/chat/sessions/{session_id}/messages", headers=headers
            )
            history.raise_for_status()
            assistant = history.json()["items"][-1]
            assert assistant["role"] == "assistant"
            assert assistant["status"] == "COMPLETED"
            record.record("历史", f"最后一条助手消息 status={assistant['status']}")

            runs = await client.get(f"/api/v1/chat/sessions/{session_id}/runs", headers=headers)
            runs.raise_for_status()
            run_body = runs.json()
            assert run_body["total"] == 1
            record.record(
                "执行轨迹",
                "runs=%d status=%s events=%d"
                % (
                    run_body["total"],
                    run_body["items"][0]["status"],
                    len(run_body["items"][0].get("events", [])),
                ),
            )

            summary = {
                "project_root": str(project_root),
                "project_id": project_id,
                "session_id": session_id,
                "chat_events": chat["events"],
                "agent_events": agent["events"],
                "approval_target": agent["approval"].get("target_path"),
                "written_file": str(target),
                "runs": run_body["total"],
                "status": "PASS",
            }
    except Exception as exc:  # 验收失败也要留下记录
        record.record("失败", f"{type(exc).__name__}: {exc}")
        summary = {"status": "FAIL", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        if target.exists():
            target.unlink()
            record.record("清理", f"已删除验收文件 {target}")

    record.dump(artifacts / "p6-pilot-acceptance.log")
    (artifacts / "p6-pilot-acceptance.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    record.record("完成", f"result={summary['status']}，记录写入 artifacts/")
    return 0 if summary.get("status") == "PASS" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="P6 试点验收")
    parser.add_argument("--project-root", type=Path, default=DEFAULT_PROJECT)
    parser.add_argument("--artifacts", type=Path, default=ROOT / "artifacts")
    args = parser.parse_args()
    if not (args.project_root / "project.godot").exists():
        raise SystemExit(f"不是有效 Godot 项目：{args.project_root}")
    return asyncio.run(run(args.project_root.resolve(), args.artifacts.resolve()))


if __name__ == "__main__":
    raise SystemExit(main())

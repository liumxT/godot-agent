"""Agent 循环资源范围推导测试（E6）。"""

from __future__ import annotations

from datetime import UTC, datetime

from modules.agent_runtime.loop import _derive_resource_scope
from modules.tool.registry import ToolView


def _tool(required_permissions: tuple[str, ...]) -> ToolView:
    now = datetime.now(UTC)
    return ToolView(
        tool_id="tol_test",
        name="project.run_command",
        version=1,
        category="COMMAND",
        description="",
        input_schema={},
        output_schema={},
        risk_level="R3",
        required_capabilities=("EXTERNAL_CALL",),
        required_permissions=required_permissions,
        execution_mode="SYNC",
        timeout_seconds=30,
        idempotency_policy="NONE",
        enabled=True,
        created_at=now,
        updated_at=now,
    )


def test_path_permission_derives_file_scope() -> None:
    scope = _derive_resource_scope(_tool(("project.write",)), {"path": "src/player.gd"})

    assert scope == ("file:res://src/player.gd",)


def test_command_tool_without_path_derives_project_scope() -> None:
    scope = _derive_resource_scope(
        _tool(("project.write",)), {"command": "git status", "timeout_seconds": 30}
    )

    assert scope == ("file:res://",)


def test_read_tool_without_path_has_no_scope() -> None:
    scope = _derive_resource_scope(_tool(("project.read",)), {"command": "x"})

    assert scope == ()

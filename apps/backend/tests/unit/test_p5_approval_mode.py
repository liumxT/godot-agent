"""聊天审批模式判定测试（P5）。"""

from __future__ import annotations

from datetime import UTC, datetime

from modules.chat.agent_runner import (
    APPROVAL_MODE_BALANCED,
    APPROVAL_MODE_STRICT,
    APPROVAL_MODE_TRUSTED,
    _mode_auto_approves,
)
from modules.tool.registry import ToolView
from modules.tool.risk import RiskAssessment


def _tool(name: str, risk_level: str, permissions: tuple[str, ...]) -> ToolView:
    now = datetime.now(UTC)
    return ToolView(
        tool_id=f"tol_{name}",
        name=name,
        version=1,
        category="COMMAND" if name == "project.run_command" else "FILE_SYSTEM",
        description="",
        input_schema={},
        output_schema={},
        risk_level=risk_level,
        required_capabilities=("EXTERNAL_CALL",) if name == "project.run_command" else (),
        required_permissions=permissions,
        execution_mode="SYNC",
        timeout_seconds=30,
        idempotency_policy="NONE",
        enabled=True,
        created_at=now,
        updated_at=now,
    )


def _assessment(
    *, approval_required: bool, changeset_required: bool, strong: bool = False
) -> RiskAssessment:
    return RiskAssessment(
        level="R4" if strong else "R3" if approval_required else "R2",
        tool_level="R3" if approval_required else "R2",
        requested_level=None,
        approval_required=approval_required,
        strong_approval_required=strong,
        changeset_required=changeset_required,
        warnings=(),
    )


def test_strict_mode_requires_confirmation() -> None:
    tool = _tool("file.write", "R2", ("project.write",))
    assessment = _assessment(approval_required=False, changeset_required=True)

    assert _mode_auto_approves(APPROVAL_MODE_STRICT, tool, assessment) is False


def test_balanced_mode_auto_approves_normal_write() -> None:
    tool = _tool("file.write", "R2", ("project.write",))
    assessment = _assessment(approval_required=False, changeset_required=True)

    assert _mode_auto_approves(APPROVAL_MODE_BALANCED, tool, assessment) is True


def test_balanced_mode_auto_approves_whitelisted_command() -> None:
    tool = _tool("project.run_command", "R3", ("project.write",))
    assessment = _assessment(approval_required=True, changeset_required=False)

    assert _mode_auto_approves(APPROVAL_MODE_BALANCED, tool, assessment) is True


def test_balanced_mode_keeps_other_risky_tool_manual() -> None:
    tool = _tool("file.delete", "R3", ("project.write",))
    assessment = _assessment(approval_required=True, changeset_required=False)

    assert _mode_auto_approves(APPROVAL_MODE_BALANCED, tool, assessment) is False


def test_balanced_mode_keeps_file_delete_manual() -> None:
    """file.delete 实际是 R2 + ChangeSet，但删除不可逆，balanced 仍须人工确认。"""

    tool = _tool("file.delete", "R2", ("project.write",))
    assessment = _assessment(approval_required=False, changeset_required=True)

    assert _mode_auto_approves(APPROVAL_MODE_BALANCED, tool, assessment) is False


def test_trusted_mode_auto_approves_but_not_strong_approval() -> None:
    tool = _tool("file.write", "R2", ("project.write",))
    normal = _assessment(approval_required=False, changeset_required=True)
    strong = _assessment(approval_required=True, changeset_required=False, strong=True)

    assert _mode_auto_approves(APPROVAL_MODE_TRUSTED, tool, normal) is True
    assert _mode_auto_approves(APPROVAL_MODE_TRUSTED, tool, strong) is False

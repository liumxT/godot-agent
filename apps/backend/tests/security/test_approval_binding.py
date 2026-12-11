"""审批与参数哈希绑定（B-07）。

审批只在“目标、版本、输入参数、资源范围、项目”全部一致且未过期时有效；
任何一项变化都必须让旧审批失效，而不是继续放行。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from _support import running_app

from core.errors import ApprovalExpired, ApprovalHashMismatch, PermissionDenied
from modules.approval.service import ApprovalService, ApprovalView
from modules.project_registry.service import ProjectRegistryService
from modules.tool.approval import ToolApprovalGate, ToolApprovalScope

_TOOL_ID = "tol_file_write"
_INPUT = {"path": "res://scenes/boss.tscn", "content": "boss"}
_RESOURCE_SCOPE = ("file:res://scenes/boss.tscn",)


def _scope(
    project_id: str,
    *,
    tool_id: str = _TOOL_ID,
    tool_version: int = 3,
    input_payload: dict[str, object] | None = None,
    resource_scope: tuple[str, ...] = _RESOURCE_SCOPE,
) -> ToolApprovalScope:
    return ToolApprovalScope(
        project_id=project_id,
        tool_id=tool_id,
        tool_version=tool_version,
        input_payload=input_payload if input_payload is not None else dict(_INPUT),
        resource_scope=resource_scope,
    )


async def _project(app, tmp_path: Path) -> str:
    root = tmp_path / "game"
    root.mkdir(exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    projects = app.state.services.get("project_registry_service", ProjectRegistryService)
    registered = await projects.register(project_root=str(root), name="Security Project")
    return registered.project_id


def _services(app) -> tuple[ToolApprovalGate, ApprovalService]:
    return (
        app.state.services.get("tool_approval_gate", ToolApprovalGate),
        app.state.services.get("approval_service", ApprovalService),
    )


async def _approved(
    gate: ToolApprovalGate, approvals: ApprovalService, scope: ToolApprovalScope
) -> ApprovalView:
    approval = await gate.request(scope, requested_by="user_1")
    return await approvals.approve(approval.approval_id, actor_id="owner_1")


def test_content_hash_is_order_insensitive_but_change_sensitive() -> None:
    baseline = _scope("proj_security")
    reordered = _scope(
        "proj_security",
        input_payload={"content": "boss", "path": "res://scenes/boss.tscn"},
    )
    assert reordered.content_hash() == baseline.content_hash()

    for changed in (
        {"path": "res://scenes/player.tscn", "content": "boss"},
        {"path": "res://scenes/boss.tscn", "content": "boss2"},
        {"path": "res://scenes/boss.tscn", "content": "boss", "extra": True},
    ):
        mutated = _scope("proj_security", input_payload=changed)
        assert mutated.content_hash() != baseline.content_hash()


async def test_pending_approval_never_authorizes(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        gate, _approvals = _services(app)
        scope = _scope(await _project(app, tmp_path))
        approval = await gate.request(scope, requested_by="user_1")

        with pytest.raises(PermissionDenied):
            await gate.ensure_approved(approval.approval_id, scope)


async def test_approved_scope_is_accepted(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        gate, approvals = _services(app)
        scope = _scope(await _project(app, tmp_path))
        approval = await _approved(gate, approvals, scope)

        accepted = await gate.ensure_approved(approval.approval_id, scope)

    assert accepted.approval_id == approval.approval_id
    assert accepted.target_hash == scope.content_hash()


async def test_each_scope_dimension_invalidates_approval(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        gate, approvals = _services(app)
        project_id = await _project(app, tmp_path)
        scope = _scope(project_id)
        approval = await _approved(gate, approvals, scope)

        mutations = {
            "input": _scope(
                project_id,
                input_payload={"path": "res://scenes/player.tscn", "content": "boss"},
            ),
            "tool_version": _scope(project_id, tool_version=4),
            "tool_id": _scope(project_id, tool_id="tol_other"),
            "resource_scope": _scope(project_id, resource_scope=("file:res://scenes/player.tscn",)),
        }
        for mutated in mutations.values():
            with pytest.raises(ApprovalHashMismatch, match="审批"):
                await gate.ensure_approved(approval.approval_id, mutated)

        with pytest.raises(PermissionDenied):
            await gate.ensure_approved(approval.approval_id, _scope("proj_other"))


async def test_expired_approval_is_rejected(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        gate, _approvals = _services(app)
        scope = _scope(await _project(app, tmp_path))
        approval = await gate.request(scope, requested_by="user_1", ttl_seconds=0)

        with pytest.raises(ApprovalExpired):
            await gate.ensure_approved(approval.approval_id, scope)


async def test_rejected_approval_never_authorizes(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        gate, approvals = _services(app)
        scope = _scope(await _project(app, tmp_path))
        approval = await gate.request(scope, requested_by="user_1")
        await approvals.reject(approval.approval_id, actor_id="owner_1")

        with pytest.raises(PermissionDenied):
            await gate.ensure_approved(approval.approval_id, scope)


async def test_decision_with_stale_hash_is_rejected(tmp_path) -> None:
    async with running_app(tmp_path) as (app, _client):
        gate, approvals = _services(app)
        scope = _scope(await _project(app, tmp_path))
        approval = await gate.request(scope, requested_by="user_1")

        with pytest.raises(ApprovalHashMismatch):
            await approvals.approve(
                approval.approval_id,
                actor_id="owner_1",
                current_target_hash="0" * 64,
            )

        accepted = await approvals.approve(
            approval.approval_id,
            actor_id="owner_1",
            current_target_hash=scope.content_hash(),
        )
        assert accepted.status == "APPROVED"

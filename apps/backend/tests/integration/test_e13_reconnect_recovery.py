"""E13-B06 断线重连与恢复回归（Workflow 中断 / Task 重复操作）。

覆盖：
- Workflow 中断后恢复：RUNNING 节点必须收敛、Workflow/Task/Attempt 进入可恢复状态；
- 二次恢复幂等，不产生重复事件；
- PAUSING / RESUMING 的 Workflow 不再滞留在中间态；
- 插件重发同一 Task 操作（取消/验收）不产生重复事件。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path

from bootstrap.application import create_app
from config.settings import load_settings
from modules.project_registry.service import ProjectRegistryService
from modules.task.service import AttemptService, TaskService
from modules.workflow.service import (
    WorkflowDefinitionService,
    WorkflowInstanceService,
    WorkflowNodeService,
    WorkflowRecoveryService,
)

_DEFINITION = {
    "nodes": [
        {"node_key": "analyze", "node_type": "AI_EXECUTION", "phase_key": "p1"},
    ],
    "phases": [{"phase_key": "p1", "name": "Phase 1", "review_required": False}],
}


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'e13b06.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


def _service(app, name: str, expected):
    return app.state.services.get(name, expected)


async def _project(app, tmp_path: Path, name: str) -> str:
    root = tmp_path / f"project_{name}"
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text("[application]\n", encoding="utf-8")
    registry = _service(app, "project_registry_service", ProjectRegistryService)
    project = await registry.register(project_root=str(root), name=f"E13 {name}")
    return project.project_id


async def _running_task(app, project_id: str, title: str):
    tasks = _service(app, "task_service", TaskService)
    task = await tasks.create(project_id=project_id, title=title)
    await tasks.transition(task.task_id, "QUEUED")
    await tasks.transition(task.task_id, "RUNNING")
    return task


async def _workflow(app, task, definition_id: str):
    instances = _service(app, "workflow_instance_service", WorkflowInstanceService)
    return await instances.create(
        project_id=task.project_id,
        task_id=task.task_id,
        definition_id=definition_id,
    )


async def test_workflow_recovery_converges_interrupted_node_and_is_idempotent(
    tmp_path: Path,
) -> None:
    async with _running(tmp_path) as app:
        definitions = _service(app, "workflow_definition_service", WorkflowDefinitionService)
        definition = await definitions.create(
            name="recovery", category="GAME_DEVELOPMENT", document=_DEFINITION
        )
        project_id = await _project(app, tmp_path, "recovery")
        task = await _running_task(app, project_id, "Recover me")
        workflow = await _workflow(app, task, definition.definition_id)
        attempts = _service(app, "task_attempt_service", AttemptService)
        attempt = await attempts.create(task.task_id, workflow_instance_id=workflow.instance_id)
        await attempts.start(attempt.attempt_id)
        nodes = _service(app, "workflow_node_service", WorkflowNodeService)
        started = await nodes.start_node(workflow.instance_id, "analyze")
        assert started.status == "RUNNING"

        recovery = _service(app, "workflow_recovery_service", WorkflowRecoveryService)
        report = await recovery.recover()
        assert report["recovered_workflows"] == 1
        assert report["recovered_nodes"] == 1
        assert report["recovered_attempts"] == 1
        assert report["recovered_tasks"] == 1

        instances = _service(app, "workflow_instance_service", WorkflowInstanceService)
        assert (await instances.get(workflow.instance_id)).status == "BLOCKED"
        tasks = _service(app, "task_service", TaskService)
        assert (await tasks.get(task.task_id)).status == "BLOCKED"
        assert (await attempts.get(attempt.attempt_id)).status == "UNKNOWN"
        node_views = await nodes.list_nodes(workflow.instance_id)
        assert [item.status for item in node_views] == ["FAILED"]
        assert node_views[0].error_ref == "RECOVERED_INTERRUPTED"

        events = await tasks.list_events(task.task_id)
        blocked = [item for item in events["items"] if item.event_type == "TASK_BLOCKED"]
        assert len(blocked) == 1

        again = await recovery.recover()
        assert again == {
            "recovered_attempts": 0,
            "recovered_tasks": 0,
            "recovered_workflows": 0,
            "recovered_nodes": 0,
        }
        after = await tasks.list_events(task.task_id)
        assert after["total"] == events["total"]


async def test_workflow_recovery_converges_stuck_pausing_and_resuming(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        definitions = _service(app, "workflow_definition_service", WorkflowDefinitionService)
        definition = await definitions.create(
            name="recovery-states", category="GAME_DEVELOPMENT", document=_DEFINITION
        )
        instances = _service(app, "workflow_instance_service", WorkflowInstanceService)
        project_id = await _project(app, tmp_path, "recovery-states")

        pausing_task = await _running_task(app, project_id, "Pausing")
        pausing = await _workflow(app, pausing_task, definition.definition_id)
        await instances.transition(pausing.instance_id, "RUNNING")
        await instances.transition(pausing.instance_id, "PAUSING")

        resuming_task = await _running_task(app, project_id, "Resuming")
        resuming = await _workflow(app, resuming_task, definition.definition_id)
        await instances.transition(resuming.instance_id, "RUNNING")
        await instances.transition(resuming.instance_id, "PAUSING")
        await instances.transition(resuming.instance_id, "PAUSED")
        await instances.transition(resuming.instance_id, "RESUMING")

        recovery = _service(app, "workflow_recovery_service", WorkflowRecoveryService)
        report = await recovery.recover()
        assert report["recovered_workflows"] == 2

        assert (await instances.get(pausing.instance_id)).status == "PAUSED"
        assert (await instances.get(resuming.instance_id)).status == "FAILED"


async def test_repeated_cancel_and_accept_do_not_duplicate_task_events(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        tasks = _service(app, "task_service", TaskService)
        project_id = await _project(app, tmp_path, "idempotent")

        task = await _running_task(app, project_id, "Cancel me")
        first = await tasks.cancel(task.task_id)
        second = await tasks.cancel(task.task_id)
        assert second.status == "CANCELLED"
        assert second.version == first.version
        events = (await tasks.list_events(task.task_id))["items"]
        assert [item.event_type for item in events].count("TASK_CANCELLED") == 1

        review_task = await _running_task(app, project_id, "Accept me")
        await tasks.request_review(review_task.task_id)
        accepted = await tasks.accept(review_task.task_id)
        again = await tasks.accept(review_task.task_id)
        assert again.status == "COMPLETED"
        assert again.version == accepted.version
        events = (await tasks.list_events(review_task.task_id))["items"]
        assert [item.event_type for item in events].count("TASK_COMPLETED") == 1
        assert len({item.event_id for item in events}) == len(events)

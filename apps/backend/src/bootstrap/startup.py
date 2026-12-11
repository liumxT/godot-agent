"""启动步骤注册（E1-T01 / T03 / T04）。

顺序对齐设计文档：配置 → 日志 → 错误处理 → 数据库 → 迁移。
迁移失败会阻断启动（E1-FI-004），由 ``LifecycleManager`` 统一回滚。
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text

from bootstrap.service_registry import ServiceRegistry
from config.service import ConfigService
from config.settings import Environment, Settings
from core.errors import validate_error_registry
from core.events.bus import EventBus
from core.events.registry import EventRegistry
from core.lifecycle.manager import LifecycleManager
from core.logging import configure_logging, flush_logging, get_logger, log_event
from core.tasks import BackgroundTaskManager
from infrastructure.database.backup import BackupService
from infrastructure.database.manager import MigrationService
from infrastructure.database.service import DatabaseService
from infrastructure.events.dispatcher import EventDispatcher
from infrastructure.secrets.store import (
    EnvFirstSecretStore,
    KeyringSecretStore,
    MemorySecretStore,
)
from infrastructure.security.bootstrap import BootstrapTokenStore
from infrastructure.security.rate_limit import ConcurrencyLimiter, SlidingWindowRateLimiter
from modules.access.service import ProjectAccessService
from modules.agent_runtime.budget import BudgetManager
from modules.agent_runtime.checkpoint import CheckpointService as AgentCheckpointService
from modules.agent_runtime.context_binding import AgentContextBindingService
from modules.agent_runtime.control import AgentControlService
from modules.agent_runtime.events import AgentEventService
from modules.agent_runtime.execution import AgentExecutionService
from modules.agent_runtime.generic import GenericAgentService
from modules.agent_runtime.instance import AgentInstanceService
from modules.agent_runtime.lifecycle import AgentLifecycleService
from modules.agent_runtime.loop import AgentExecutionLoop
from modules.agent_runtime.model_binding import AgentModelBindingService
from modules.agent_runtime.observability import AgentObservabilityService
from modules.agent_runtime.planning import PlanningService
from modules.agent_runtime.recovery import RecoveryCoordinator
from modules.agent_runtime.run_registry import AgentInstanceRunRegistry
from modules.agent_runtime.scheduler import AgentScheduler
from modules.agent_runtime.service import DefinitionRegistryService
from modules.agent_runtime.tool_binding import AgentToolBindingService
from modules.agent_runtime.worker import AgentExecutionRunner
from modules.approval.repository import ApprovalRepository
from modules.approval.service import ApprovalService
from modules.asset_pipeline.briefs import AssetBriefService
from modules.asset_pipeline.dashboard import AssetDashboardService
from modules.asset_pipeline.delivery import AssetDeliveryService
from modules.asset_pipeline.dependencies import AssetDependencyService
from modules.asset_pipeline.generation import GenerationOrchestrator
from modules.asset_pipeline.imports import GodotImportService
from modules.asset_pipeline.license import LicenseService
from modules.asset_pipeline.processing import ProcessingPipelineService
from modules.asset_pipeline.provenance import ProvenanceService
from modules.asset_pipeline.quality import QualityControlService
from modules.asset_pipeline.recovery import AssetRecoveryService
from modules.asset_pipeline.service import AssetService
from modules.asset_pipeline.storage import AssetStorage
from modules.asset_pipeline.versioning import AssetVersionService
from modules.audit.service import AuditService
from modules.bridge_event.service import BridgeEventService
from modules.bridge_metrics import BridgeMetrics
from modules.build_release.adapter import GodotHeadlessAdapter, LocalProcessExecutor
from modules.build_release.artifacts import ArtifactRegistryService
from modules.build_release.dashboard import BuildReleaseDashboardService
from modules.build_release.orchestrator import BuildOrchestrator
from modules.build_release.packaging import PackagingService
from modules.build_release.provenance import BuildProvenanceService
from modules.build_release.release_approvals import ReleaseApprovalService
from modules.build_release.release_candidates import ReleaseCandidateService
from modules.build_release.release_manager import ReleaseManagerService
from modules.build_release.service import BuildReleaseService
from modules.build_release.signing import SigningService
from modules.build_release.smoke_test import ArtifactVerificationService, SmokeTestService
from modules.changeset.repository import ChangeSetRepository
from modules.changeset.service import ChangeSetService
from modules.chat.agent_runner import ChatAgentRunner
from modules.chat.retention import ChatRetentionService, ChatRetentionTask
from modules.chat.service import ChatService
from modules.client.service import AuthCleanupTask, AuthService, ClientService
from modules.context.service import ContextAssemblyService
from modules.demo_game.service import DemoGameService
from modules.editor_command.hub import EditorCommandHub
from modules.editor_session.models import EditorSessionModel
from modules.editor_session.service import EditorSessionService
from modules.lease.service import LeaseService
from modules.model_gateway.configuration import ProviderConfigurationService
from modules.model_gateway.gateway import ModelGatewayService
from modules.model_gateway.providers.deepseek import (
    DEEPSEEK_SECRET_ENV_MAP,
    ensure_deepseek,
)
from modules.model_gateway.providers.registry import default_adapter_registry
from modules.model_gateway.registry import ModelRegistryService
from modules.model_gateway.routing import ModelRoutingService
from modules.multi_agent.budget import TeamBudgetService
from modules.multi_agent.communication import MessageService
from modules.multi_agent.conflicts import ConflictService
from modules.multi_agent.context import SharedContextService
from modules.multi_agent.lead import IntegrationService, LeadAgentService
from modules.multi_agent.observability import TeamObservabilityService
from modules.multi_agent.orchestrator import OrchestratorService
from modules.multi_agent.resources import (
    ParallelExecutionManager,
    ResourceCoordinatorService,
)
from modules.multi_agent.review import ReviewService
from modules.multi_agent.service import (
    AgentTeamService,
    AssignmentService,
    CapabilityRegistryService,
    CollaborationService,
    HandoffService,
)
from modules.multi_agent.specialized import SpecializedAgentCatalog
from modules.multi_agent.workflows import GameWorkflowService
from modules.product.configuration import ProductConfigurationService
from modules.product.diagnostics import DiagnosticsService
from modules.product.installer import InstallationService
from modules.product.licensing import LicenseService as ProductLicenseService
from modules.product.migrations import ProductMigrationService
from modules.product.privacy import PrivacyService
from modules.product.recovery import RecoveryService
from modules.product.release_pipeline import ProductReleaseService
from modules.product.service import ProductService
from modules.product.updates import UpdateService
from modules.project.service import ProjectService
from modules.project_registry.service import (
    ProjectConfigurationService,
    ProjectLifecycleService,
    ProjectRegistryService,
)
from modules.prompt.service import PromptService
from modules.requirement.service import RequirementService
from modules.runtime.service import RuntimeService
from modules.session.service import SessionService
from modules.snapshot.service import SnapshotService
from modules.task.repository import TaskRepository
from modules.task.service import (
    AttemptService,
    CheckpointService,
    DependencyService,
    TaskService,
)
from modules.tool.adapters import ToolAdapterRegistry
from modules.tool.approval import ToolApprovalGate
from modules.tool.audit import ToolAuditService
from modules.tool.catalog import ensure_builtin_tools
from modules.tool.command_adapter import CommandToolAdapter
from modules.tool.execution import ToolExecutionService
from modules.tool.file_adapter import FileToolAdapter
from modules.tool.godot_adapter import GodotToolAdapter
from modules.tool.locks import ResourceLockService
from modules.tool.permissions import ToolPermissionEngine
from modules.tool.policy_sensitive import SensitiveAccessRegistry
from modules.tool.recovery import ToolRecoveryService
from modules.tool.registry import ToolRegistryService
from modules.tool.verification import ToolVerificationService
from modules.verification.orchestrator import VerificationOrchestrator
from modules.verification.service import VerificationService
from modules.workflow.repository import WorkflowInstanceRepository
from modules.workflow.service import (
    WorkflowDefinitionService,
    WorkflowInstanceService,
    WorkflowNodeService,
    WorkflowPhaseService,
    WorkflowRecoveryService,
    WorkflowScheduler,
)

STARTUP_STEP_TIMEOUT = 5.0
DATABASE_STARTUP_TIMEOUT = 10.0
MIGRATION_STARTUP_TIMEOUT = 60.0
EVENT_STARTUP_TIMEOUT = 5.0
AUTH_STARTUP_TIMEOUT = 10.0


def file_log_dir(settings: Settings) -> Path | None:
    """测试环境默认不写日志文件，避免污染工作目录与并行用例。"""

    if settings.environment is Environment.test:
        return None
    return Path(settings.log_dir)


_TASK_UNFINISHED = (
    "QUEUED",
    "RUNNING",
    "PAUSING",
    "PAUSED",
    "RESUMING",
    "WAITING_APPROVAL",
    "WAITING_USER",
    "BLOCKED",
    "REVIEW_PENDING",
)
_WORKFLOW_UNFINISHED = frozenset(
    {
        "READY",
        "RUNNING",
        "PAUSING",
        "PAUSED",
        "RESUMING",
        "WAITING_APPROVAL",
        "WAITING_USER",
        "BLOCKED",
    }
)
_CHANGESET_UNFINISHED = frozenset(
    {"DRAFT", "VALIDATING", "READY_FOR_APPROVAL", "APPROVED", "APPLYING"}
)


def _project_blockers(database: DatabaseService):
    """归档前汇总未完成操作；只读查询，不修改其他模块状态。"""

    async def blockers(project_id: str) -> dict[str, int]:
        async with database.session() as session:
            task_repository = TaskRepository(session)
            running_tasks = 0
            for status in _TASK_UNFINISHED:
                running_tasks += await task_repository.count_by_status(project_id, status)
            workflows = await WorkflowInstanceRepository(session).list_page_by_project(
                project_id, limit=200, offset=0
            )
            running_workflows = sum(
                1 for item in workflows.items if item.status in _WORKFLOW_UNFINISHED
            )
            approvals = await ApprovalRepository(session).list_page(
                project_id=project_id, status="PENDING", limit=1, offset=0
            )
            changesets = await ChangeSetRepository(session).list_page(
                project_id=project_id, status=None, limit=200, offset=0
            )
            open_changesets = sum(
                1 for item in changesets.items if item.status in _CHANGESET_UNFINISHED
            )
            active_editor_sessions = (
                await session.scalar(
                    select(func.count())
                    .select_from(EditorSessionModel)
                    .where(
                        EditorSessionModel.project_id == project_id,
                        EditorSessionModel.binding_status.in_(("CONNECTED", "RECOVERING")),
                    )
                )
                or 0
            )
        return {
            "running_tasks": running_tasks,
            "running_workflows": running_workflows,
            "pending_approvals": approvals.total,
            "open_changesets": open_changesets,
            "active_editor_sessions": active_editor_sessions,
        }

    return blockers


def apply_logging(settings: Settings) -> None:
    configure_logging(
        settings.log_level.value,
        log_dir=file_log_dir(settings),
    )


def start_agent_recovery_sweep(
    *,
    task_manager: BackgroundTaskManager,
    services: ServiceRegistry,
    logger: logging.Logger,
) -> asyncio.Task[Any] | None:
    """启动受管的 Agent 恢复扫描；没有恢复协调器时不启动任务。"""

    recovery = services.try_get("agent_recovery_coordinator")
    if not isinstance(recovery, RecoveryCoordinator):
        return None

    async def _sweep() -> None:
        try:
            results = await recovery.recover_all()
        except Exception:
            # 恢复失败不能阻断启动，只记录日志。
            logger.exception("agent_recovery_failed")
            return
        log_event(
            logger,
            logging.INFO,
            "agent_recovery_completed",
            message=f"recovered={len(results)}",
        )

    return task_manager.create(_sweep(), name="agent-recovery-sweep")


def register_startup_steps(
    manager: LifecycleManager, *, settings: Settings, services: ServiceRegistry
) -> None:
    logger = get_logger("backend.lifecycle")

    def _init_config() -> None:
        service = ConfigService(settings, on_hot_reload=apply_logging)
        services.register("config", service)
        service.log_loaded("startup")

    def _init_logging() -> None:
        apply_logging(settings)
        log_event(logger, logging.INFO, "logging_ready", component="logging")

    async def _init_database() -> None:
        service = DatabaseService(settings)
        await service.initialize()
        services.register("database", service)

    async def _dispose_database() -> None:
        service = services.try_get("database")
        if isinstance(service, DatabaseService):
            await service.dispose()

    async def _run_migrations() -> None:
        database = services.get("database", DatabaseService)
        migration = MigrationService(settings, database=database)
        await migration.run()
        services.register("migration", migration)

    async def _run_schema_upgrade() -> None:
        """仅把 schema 升级到 head，不注册服务。

        供 ``ProductMigrationService.execute`` 作为可重复调用的真实 runner：
        启动阶段已由 ``_run_migrations`` 注册过 ``migration`` 服务，这里若再
        ``register`` 会触发“服务重复注册”异常并被吞进 ``RECOVERY_REQUIRED``，
        造成假失败。升级本身（alembic ``upgrade head``）是幂等的，可重复调用。
        """
        database = services.get("database", DatabaseService)
        await MigrationService(settings, database=database).run()

    async def _init_auth() -> None:
        database = services.get("database", DatabaseService)
        is_test = settings.environment is Environment.test
        secret_store = (
            MemorySecretStore()
            if is_test
            else EnvFirstSecretStore(KeyringSecretStore(), DEEPSEEK_SECRET_ENV_MAP)
        )
        bootstrap = BootstrapTokenStore(
            settings.data_dir,
            filename=settings.bootstrap_token_file,
            persist=not is_test,
        )
        bootstrap.ensure()
        limiter = SlidingWindowRateLimiter(settings.rate_limit_auth_per_minute)
        audit_service = AuditService(database, fail_closed=settings.audit_fail_closed)
        client_service = ClientService(database, secret_store, audit=audit_service)
        auth_service = AuthService(
            database,
            secret_store,
            challenge_ttl_seconds=settings.auth_challenge_ttl_seconds,
            access_token_ttl_seconds=settings.access_token_ttl_seconds,
            token_retention_days=settings.token_retention_days,
            limiter=limiter,
            audit=audit_service,
        )
        cleanup = AuthCleanupTask(
            auth_service, interval_seconds=settings.auth_cleanup_interval_seconds
        )
        session_service = SessionService(
            database,
            ttl_seconds=settings.session_ttl_seconds,
            max_ttl_seconds=settings.session_max_ttl_seconds,
            retention_days=settings.session_retention_days,
            audit=audit_service,
        )
        access_service = ProjectAccessService(
            database,
            ttl_seconds=settings.project_access_ttl_seconds,
            audit=audit_service,
        )
        rate_limiter = SlidingWindowRateLimiter(settings.rate_limit_default_per_minute)
        concurrency_limiter = ConcurrencyLimiter(settings.rate_limit_max_concurrency)
        project_service = ProjectService(database)
        editor_session_service = EditorSessionService(database)
        lease_service = LeaseService(
            database,
            ttl_seconds=settings.bridge_lease_ttl_seconds,
            audit=audit_service,
        )
        bridge_event_service = BridgeEventService(
            database,
            retention_days=settings.bridge_event_retention_days,
        )
        snapshot_service = SnapshotService(
            database,
            ttl_seconds=settings.bridge_snapshot_ttl_seconds,
            keep_per_session=settings.bridge_snapshot_keep_per_session,
        )
        runtime_service = RuntimeService(database)
        project_registry_service = ProjectRegistryService(database, identity=project_service)
        project_configuration_service = ProjectConfigurationService(database)
        task_service = TaskService(database)
        task_attempt_service = AttemptService(database)
        task_dependency_service = DependencyService(database)
        task_checkpoint_service = CheckpointService(database)
        workflow_definition_service = WorkflowDefinitionService(database)
        workflow_instance_service = WorkflowInstanceService(database, tasks=task_service)
        workflow_node_service = WorkflowNodeService(
            database, tasks=task_service, instances=workflow_instance_service
        )
        workflow_phase_service = WorkflowPhaseService(
            database,
            nodes=workflow_node_service,
            instances=workflow_instance_service,
            tasks=task_service,
        )
        workflow_scheduler = WorkflowScheduler(
            database,
            nodes=workflow_node_service,
            instances=workflow_instance_service,
        )
        workflow_recovery_service = WorkflowRecoveryService(database, tasks=task_service)
        requirement_service = RequirementService(database)
        approval_service = ApprovalService(database)
        changeset_service = ChangeSetService(database, approvals=approval_service)
        adapter_registry = default_adapter_registry()
        provider_configuration_service = ProviderConfigurationService(
            database,
            secret_store,
            adapters=adapter_registry,
            default_timeout_seconds=settings.model_gateway_default_timeout_seconds,
            # 测试环境不访问真实 Provider，避免网络依赖导致 CI 不稳定。
            verify_credentials=settings.environment is not Environment.test,
        )
        model_registry_service = ModelRegistryService(database)
        model_routing_service = ModelRoutingService(
            model_registry_service,
            mode=settings.model_gateway_mode,
            default_model_key=settings.model_gateway_default_model_key,
        )
        model_gateway_service = ModelGatewayService(
            database,
            secret_store,
            model_registry_service,
            adapters=adapter_registry,
            max_request_bytes=settings.model_gateway_max_request_bytes,
            max_retries=settings.model_gateway_max_retries,
            retry_backoff_seconds=settings.model_gateway_retry_backoff_seconds,
            default_timeout_seconds=settings.model_gateway_default_timeout_seconds,
        )
        project_lifecycle_service = ProjectLifecycleService(
            database,
            blockers=_project_blockers(database),
        )
        prompt_service = PromptService(database)
        context_assembly_service = ContextAssemblyService(
            database,
            projects=project_registry_service,
            configurations=project_configuration_service,
            tasks=task_service,
            attempts=task_attempt_service,
            workflows=workflow_instance_service,
        )
        tool_registry_service = ToolRegistryService(database)
        agent_definition_registry_service = DefinitionRegistryService(
            database,
            prompts=prompt_service,
            tools=tool_registry_service,
        )
        capability_registry_service = CapabilityRegistryService(database)
        agent_team_service = AgentTeamService(database)
        assignment_service = AssignmentService(database)
        handoff_service = HandoffService(database)
        collaboration_service = CollaborationService(database)
        shared_context_service = SharedContextService(database)
        message_service = MessageService(database)
        integration_service = IntegrationService(database)
        lead_agent_service = LeadAgentService(
            database,
            teams=agent_team_service,
            integrations=integration_service,
        )
        resource_coordinator_service = ResourceCoordinatorService(database)
        parallel_execution_manager = ParallelExecutionManager(
            database,
            teams=agent_team_service,
            assignments=assignment_service,
        )
        conflict_service = ConflictService(
            database,
            assignments=assignment_service,
        )
        specialized_agent_catalog = SpecializedAgentCatalog(
            definitions=agent_definition_registry_service,
            prompts=prompt_service,
        )
        game_workflow_service = GameWorkflowService(
            definitions=workflow_definition_service,
            instances=workflow_instance_service,
        )
        review_service = ReviewService(database, assignments=assignment_service)
        team_budget_service = TeamBudgetService(database)
        team_observability_service = TeamObservabilityService(
            database,
            teams=agent_team_service,
            assignments=assignment_service,
            handoffs=handoff_service,
            conflicts=conflict_service,
            integrations=integration_service,
            reviews=review_service,
            budgets=team_budget_service,
            lead=lead_agent_service,
        )
        orchestrator_service = OrchestratorService(
            database,
            tasks=task_service,
            attempts=task_attempt_service,
            definitions=agent_definition_registry_service,
            capabilities=capability_registry_service,
            teams=agent_team_service,
            assignments=assignment_service,
            handoffs=handoff_service,
            contexts=shared_context_service,
            tools=tool_registry_service,
        )
        agent_event_service = AgentEventService(database)
        agent_instance_service = AgentInstanceService(
            database,
            definitions=agent_definition_registry_service,
            tasks=task_service,
            attempts=task_attempt_service,
            events=agent_event_service,
        )
        agent_lifecycle_service = AgentLifecycleService(
            database,
            instances=agent_instance_service,
            events=agent_event_service,
            definitions=agent_definition_registry_service,
            prompts=prompt_service,
            tools=tool_registry_service,
        )
        agent_scheduler = AgentScheduler(database, lifecycle=agent_lifecycle_service)
        tool_approval_gate = ToolApprovalGate(approval_service)
        tool_permission_engine = ToolPermissionEngine(
            access=access_service,
            tasks=task_service,
            tools=tool_registry_service,
            approvals=tool_approval_gate,
        )
        tool_adapter_registry = ToolAdapterRegistry()
        tool_lock_service = ResourceLockService(database)
        tool_audit_service = ToolAuditService(database)
        tool_verification_service = ToolVerificationService(database)
        tool_recovery_service = ToolRecoveryService(
            database,
            tools=tool_registry_service,
            adapters=tool_adapter_registry,
            verifications=tool_verification_service,
            audits=tool_audit_service,
        )
        editor_command_hub = EditorCommandHub()
        sensitive_grants = SensitiveAccessRegistry()
        tool_adapter_registry.register(GodotToolAdapter(editor_command_hub))
        tool_adapter_registry.register(CommandToolAdapter(project_registry_service))
        tool_adapter_registry.register(
            FileToolAdapter(
                project_registry_service,
                hub=editor_command_hub,
                grants=sensitive_grants,
            )
        )
        try:
            await ensure_builtin_tools(tool_registry_service)
        except Exception:  # noqa: BLE001 - 内置工具登记失败不阻断启动
            log_event(
                logger,
                logging.ERROR,
                "tool_catalog_failed",
                component="tool",
            )
        try:
            await capability_registry_service.ensure_builtin_capabilities()
        except Exception:  # noqa: BLE001 - 内置能力登记失败不阻断启动
            log_event(
                logger,
                logging.ERROR,
                "capability_catalog_failed",
                component="multi_agent",
            )
        if settings.environment is not Environment.test:
            try:
                await ensure_deepseek(
                    model_registry_service,
                    provider_configuration_service,
                    secret_store,
                    endpoint=settings.model_gateway_deepseek_endpoint,
                    input_price=settings.model_gateway_deepseek_input_price,
                    output_price=settings.model_gateway_deepseek_output_price,
                )
            except Exception:  # noqa: BLE001 - 接入登记失败不阻断启动，调用时仍显式报错
                log_event(
                    logger,
                    logging.ERROR,
                    "deepseek_setup_failed",
                    component="model_gateway",
                    error_code="INFRASTRUCTURE_ERROR",
                )
        try:
            await auth_service.purge_expired()
            await session_service.expire_stale()
            await access_service.expire_stale()
            await lease_service.expire_stale()
            await tool_lock_service.expire_stale()
            await bridge_event_service.prune()
            await snapshot_service.prune_expired()
            await runtime_service.expire_stale(
                timeout_seconds=settings.bridge_runtime_timeout_seconds
            )
        except Exception:  # noqa: BLE001 - 清理失败不阻断启动
            log_event(
                logger,
                logging.WARNING,
                "auth_cleanup_failed",
                component="auth",
                error_code="INFRASTRUCTURE_ERROR",
            )
        try:
            await workflow_recovery_service.recover()
        except Exception:  # noqa: BLE001 - 恢复失败不阻断启动，但需留痕
            log_event(
                logger,
                logging.ERROR,
                "workflow_recovery_failed",
                component="workflow",
                error_code="INFRASTRUCTURE_ERROR",
            )
        if tool_adapter_registry.names():
            try:
                await tool_recovery_service.recover_pending()
            except Exception:  # noqa: BLE001 - 工具恢复失败不阻断启动
                log_event(
                    logger,
                    logging.ERROR,
                    "tool_recovery_failed",
                    component="tool",
                    error_code="INFRASTRUCTURE_ERROR",
                )
        await cleanup.start()

        services.register("secret_store", secret_store)
        services.register("bootstrap_token", bootstrap)
        services.register("audit_service", audit_service)
        services.register("auth_rate_limiter", limiter)
        services.register("client_service", client_service)
        services.register("auth_service", auth_service)
        services.register("auth_cleanup", cleanup)
        services.register("session_service", session_service)
        services.register("project_service", project_service)
        services.register("editor_session_service", editor_session_service)
        services.register("lease_service", lease_service)
        services.register("bridge_event_service", bridge_event_service)
        services.register("snapshot_service", snapshot_service)
        services.register("runtime_service", runtime_service)
        services.register("project_registry_service", project_registry_service)
        services.register("project_configuration_service", project_configuration_service)
        services.register("project_lifecycle_service", project_lifecycle_service)
        services.register("task_service", task_service)
        services.register("task_attempt_service", task_attempt_service)
        services.register("task_dependency_service", task_dependency_service)
        services.register("task_checkpoint_service", task_checkpoint_service)
        services.register("workflow_definition_service", workflow_definition_service)
        services.register("workflow_instance_service", workflow_instance_service)
        services.register("workflow_node_service", workflow_node_service)
        services.register("workflow_phase_service", workflow_phase_service)
        services.register("workflow_scheduler", workflow_scheduler)
        services.register("workflow_recovery_service", workflow_recovery_service)
        services.register("requirement_service", requirement_service)
        services.register("approval_service", approval_service)
        services.register("changeset_service", changeset_service)
        services.register("provider_configuration_service", provider_configuration_service)
        services.register("model_registry_service", model_registry_service)
        services.register("model_routing_service", model_routing_service)
        services.register("model_gateway_service", model_gateway_service)
        services.register("prompt_service", prompt_service)
        services.register("context_assembly_service", context_assembly_service)
        chat_service = ChatService(
            database,
            projects=project_registry_service,
            gateway=model_gateway_service,
            routing=model_routing_service,
            registry=model_registry_service,
            prompts=prompt_service,
            contexts=context_assembly_service,
            retention_days=settings.chat_retention_days,
            max_messages_per_session=settings.chat_max_messages_per_session,
            default_model_key=settings.model_gateway_default_model_key,
            default_max_output_tokens=settings.chat_default_max_output_tokens,
            history_max_messages=settings.chat_history_max_messages,
            context_max_chars=settings.chat_context_max_chars,
            system_prompt_name=settings.chat_system_prompt_name,
        )
        chat_retention_service = ChatRetentionService(
            database, retention_days=settings.chat_retention_days
        )
        chat_retention_task = ChatRetentionTask(
            chat_retention_service, interval_seconds=settings.chat_cleanup_interval_seconds
        )
        services.register("chat_service", chat_service)
        services.register("chat_retention_service", chat_retention_service)
        services.register("chat_retention_task", chat_retention_task)
        if settings.environment is not Environment.test:
            await chat_retention_task.start()
        services.register("tool_registry_service", tool_registry_service)
        services.register("agent_definition_registry_service", agent_definition_registry_service)
        services.register("capability_registry_service", capability_registry_service)
        services.register("agent_team_service", agent_team_service)
        services.register("assignment_service", assignment_service)
        services.register("handoff_service", handoff_service)
        services.register("collaboration_service", collaboration_service)
        services.register("shared_context_service", shared_context_service)
        services.register("message_service", message_service)
        services.register("integration_service", integration_service)
        services.register("lead_agent_service", lead_agent_service)
        services.register("resource_coordinator_service", resource_coordinator_service)
        services.register("parallel_execution_manager", parallel_execution_manager)
        services.register("conflict_service", conflict_service)
        services.register("specialized_agent_catalog", specialized_agent_catalog)
        services.register("game_workflow_service", game_workflow_service)
        services.register("review_service", review_service)
        services.register("team_budget_service", team_budget_service)
        services.register("team_observability_service", team_observability_service)
        services.register("orchestrator_service", orchestrator_service)
        services.register("agent_event_service", agent_event_service)
        services.register("agent_instance_service", agent_instance_service)
        services.register("agent_lifecycle_service", agent_lifecycle_service)
        services.register("agent_scheduler", agent_scheduler)
        services.register(
            "generic_agent_service",
            GenericAgentService(
                definitions=agent_definition_registry_service,
                prompts=services.get("prompt_service", PromptService),
                tools=services.get("tool_registry_service", ToolRegistryService),
                data_dir=settings.data_dir,
            ),
        )
        services.register(
            "agent_execution_service",
            AgentExecutionService(database, events=agent_event_service),
        )
        services.register(
            "agent_planning_service",
            PlanningService(database, events=agent_event_service),
        )
        services.register("agent_budget_manager", BudgetManager(database))
        services.register(
            "agent_checkpoint_service",
            AgentCheckpointService(database, events=agent_event_service),
        )
        services.register(
            "agent_context_binding_service",
            AgentContextBindingService(
                prompts=services.get("prompt_service", PromptService),
                contexts=services.get("context_assembly_service", ContextAssemblyService),
            ),
        )
        services.register(
            "agent_model_binding_service",
            AgentModelBindingService(
                definitions=agent_definition_registry_service,
                routing=services.get("model_routing_service", ModelRoutingService),
                gateway=services.get("model_gateway_service", ModelGatewayService),
                registry=services.get("model_registry_service", ModelRegistryService),
            ),
        )
        services.register("tool_approval_gate", tool_approval_gate)
        services.register("tool_permission_engine", tool_permission_engine)
        services.register("tool_adapter_registry", tool_adapter_registry)
        services.register("tool_lock_service", tool_lock_service)
        services.register("tool_audit_service", tool_audit_service)
        services.register("tool_verification_service", tool_verification_service)
        services.register("tool_recovery_service", tool_recovery_service)
        services.register("tool_sensitive_grants", sensitive_grants)
        services.register("editor_command_hub", editor_command_hub)
        services.register("project_access_service", access_service)
        services.register("bridge_metrics", BridgeMetrics())
        services.register("rate_limiter", rate_limiter)
        services.register("concurrency_limiter", concurrency_limiter)
        log_event(logger, logging.INFO, "auth_ready", component="auth")

    async def _stop_auth() -> None:
        cleanup = services.try_get("auth_cleanup")
        if isinstance(cleanup, AuthCleanupTask):
            await cleanup.stop()
        chat_retention = services.try_get("chat_retention_task")
        if isinstance(chat_retention, ChatRetentionTask):
            await chat_retention.stop()

    async def _init_events() -> None:
        database = services.get("database", DatabaseService)
        task_manager = BackgroundTaskManager(
            logger=get_logger("backend.tasks"),
            shutdown_timeout=5.0,
        )
        services.register("background_tasks", task_manager)
        run_registry = AgentInstanceRunRegistry()
        services.register("agent_run_registry", run_registry)
        registry = EventRegistry()
        bus = EventBus(registry)
        dispatcher = EventDispatcher(
            database,
            registry,
            poll_interval=settings.event_poll_interval_ms / 1000,
            batch_size=settings.event_batch_size,
            max_retries=settings.event_max_retries,
        )
        services.register("event_registry", registry)
        services.register("event_bus", bus)
        services.register("event_dispatcher", dispatcher)
        execution_service = ToolExecutionService(
            database,
            tools=services.get("tool_registry_service", ToolRegistryService),
            permissions=services.get("tool_permission_engine", ToolPermissionEngine),
            locks=services.get("tool_lock_service", ResourceLockService),
            verifications=services.get("tool_verification_service", ToolVerificationService),
            audits=services.get("tool_audit_service", ToolAuditService),
            recovery=services.get("tool_recovery_service", ToolRecoveryService),
            adapters=services.get("tool_adapter_registry", ToolAdapterRegistry),
            changesets=services.try_get("changeset_service"),
            events=bus,
        )
        services.register("tool_execution_service", execution_service)
        services.register(
            "agent_tool_binding_service",
            AgentToolBindingService(
                tools=services.get("tool_registry_service", ToolRegistryService),
                execution=execution_service,
            ),
        )
        services.register(
            "agent_execution_loop",
            AgentExecutionLoop(
                instances=services.get("agent_instance_service", AgentInstanceService),
                lifecycle=services.get("agent_lifecycle_service", AgentLifecycleService),
                executions=services.get("agent_execution_service", AgentExecutionService),
                events=services.get("agent_event_service", AgentEventService),
                planning=services.get("agent_planning_service", PlanningService),
                context=services.get("agent_context_binding_service", AgentContextBindingService),
                models=services.get("agent_model_binding_service", AgentModelBindingService),
                tools=services.get("agent_tool_binding_service", AgentToolBindingService),
                budget=services.get("agent_budget_manager", BudgetManager),
                checkpoints=services.get("agent_checkpoint_service", AgentCheckpointService),
            ),
        )
        services.register(
            "agent_execution_runner",
            AgentExecutionRunner(
                loop_provider=lambda: services.get("agent_execution_loop"),
                scheduler=services.get("agent_scheduler"),
                task_manager=task_manager,
                run_registry=run_registry,
            ),
        )
        services.register(
            "chat_agent_runner",
            ChatAgentRunner(
                chat=services.get("chat_service", ChatService),
                projects=services.get("project_registry_service", ProjectRegistryService),
                tasks=services.get("task_service", TaskService),
                attempts=services.get("task_attempt_service", AttemptService),
                generic=services.get("generic_agent_service", GenericAgentService),
                instances=services.get("agent_instance_service", AgentInstanceService),
                lifecycle=services.get("agent_lifecycle_service", AgentLifecycleService),
                executions=services.get("agent_execution_service", AgentExecutionService),
                loop=services.get("agent_execution_loop", AgentExecutionLoop),
                events=services.get("agent_event_service", AgentEventService),
                checkpoints=services.get("agent_checkpoint_service", AgentCheckpointService),
                tools=services.get("agent_tool_binding_service", AgentToolBindingService),
                approvals=services.get("tool_approval_gate", ToolApprovalGate),
                approval_service=services.get("approval_service", ApprovalService),
                changesets=services.get("changeset_service", ChangeSetService),
                database=services.get("database", DatabaseService),
                run_registry=run_registry,
                task_manager=task_manager,
                approval_mode=settings.agent_approval_mode,
            ),
        )
        services.register(
            "agent_control_service",
            AgentControlService(
                instances=services.get("agent_instance_service", AgentInstanceService),
                lifecycle=services.get("agent_lifecycle_service", AgentLifecycleService),
                executions=services.get("agent_execution_service", AgentExecutionService),
                events=services.get("agent_event_service", AgentEventService),
                checkpoints=services.get("agent_checkpoint_service", AgentCheckpointService),
                planning=services.get("agent_planning_service", PlanningService),
                models=services.get("agent_model_binding_service", AgentModelBindingService),
                tools=services.get("agent_tool_binding_service", AgentToolBindingService),
                contexts=services.get("agent_context_binding_service", AgentContextBindingService),
                budget=services.get("agent_budget_manager", BudgetManager),
                access=services.get("project_access_service", ProjectAccessService),
                approvals=services.try_get("tool_approval_gate"),
            ),
        )
        services.register(
            "agent_recovery_coordinator",
            RecoveryCoordinator(
                database,
                instances=services.get("agent_instance_service", AgentInstanceService),
                lifecycle=services.get("agent_lifecycle_service", AgentLifecycleService),
                executions=services.get("agent_execution_service", AgentExecutionService),
                events=services.get("agent_event_service", AgentEventService),
                checkpoints=services.get("agent_checkpoint_service", AgentCheckpointService),
            ),
        )
        services.register(
            "agent_observability_service",
            AgentObservabilityService(
                database,
                instances=services.get("agent_instance_service", AgentInstanceService),
                executions=services.get("agent_execution_service", AgentExecutionService),
                events=services.get("agent_event_service", AgentEventService),
                planning=services.get("agent_planning_service", PlanningService),
                checkpoints=services.get("agent_checkpoint_service", AgentCheckpointService),
                tasks=services.get("task_service", TaskService),
                attempts=services.get("task_attempt_service", AttemptService),
            ),
        )
        if settings.environment != "test":
            await services.get("generic_agent_service", GenericAgentService).ensure()
        services.register("asset_storage", AssetStorage(Path(settings.data_dir) / "assets"))
        services.register("asset_service", AssetService(database, events=bus))
        services.register("asset_version_service", AssetVersionService(database, events=bus))
        services.register("asset_brief_service", AssetBriefService(database))
        services.register(
            "asset_generation_orchestrator",
            GenerationOrchestrator(
                database,
                gateway=services.get("model_gateway_service", ModelGatewayService),
                storage=services.get("asset_storage", AssetStorage),
                versions=services.get("asset_version_service", AssetVersionService),
                briefs=services.get("asset_brief_service", AssetBriefService),
                events=bus,
            ),
        )
        services.register(
            "asset_processing_pipeline",
            ProcessingPipelineService(
                database,
                storage=services.get("asset_storage", AssetStorage),
                versions=services.get("asset_version_service", AssetVersionService),
                events=bus,
            ),
        )
        services.register(
            "asset_quality_control",
            QualityControlService(
                database,
                storage=services.get("asset_storage", AssetStorage),
                events=bus,
            ),
        )
        services.register(
            "asset_import_service",
            GodotImportService(
                database,
                hub=services.get("editor_command_hub", EditorCommandHub),
                projects=services.get("project_registry_service", ProjectRegistryService),
                events=bus,
            ),
        )
        services.register("asset_provenance_service", ProvenanceService(database, events=bus))
        services.register("asset_license_service", LicenseService(database, events=bus))
        services.register("asset_dependency_service", AssetDependencyService(database, events=bus))
        services.register(
            "asset_delivery_service",
            AssetDeliveryService(
                database,
                changesets=services.get("changeset_service", ChangeSetService),
                quality=services.get("asset_quality_control", QualityControlService),
                licenses=services.get("asset_license_service", LicenseService),
                provenance=services.get("asset_provenance_service", ProvenanceService),
                approvals=services.get("approval_service", ApprovalService),
                events=bus,
            ),
        )
        services.register(
            "asset_recovery_service",
            AssetRecoveryService(
                database,
                generations=services.get("asset_generation_orchestrator", GenerationOrchestrator),
                processing=services.get("asset_processing_pipeline", ProcessingPipelineService),
                imports=services.get("asset_import_service", GodotImportService),
                deliveries=services.get("asset_delivery_service", AssetDeliveryService),
                events=bus,
            ),
        )
        services.register(
            "verification_service",
            VerificationService(
                database,
                requirements=services.get("requirement_service", RequirementService),
                projects=services.try_get("project_registry_service"),
                changesets=services.try_get("changeset_service"),
            ),
        )
        services.register(
            "verification_orchestrator",
            VerificationOrchestrator(services.get("verification_service", VerificationService)),
        )
        build_release_service = BuildReleaseService(database)
        services.register("build_release_service", build_release_service)
        await build_release_service.ensure_platform_capabilities()
        services.register(
            "build_orchestrator",
            BuildOrchestrator(
                database,
                builds=build_release_service,
                executor=LocalProcessExecutor(),
                godot_adapter=GodotHeadlessAdapter(os.environ.get("GODOT_BIN", "godot")),
                projects=services.try_get("project_registry_service"),
            ),
        )
        artifact_service = ArtifactRegistryService(
            database, projects=services.try_get("project_registry_service")
        )
        services.register("artifact_registry_service", artifact_service)
        services.register(
            "packaging_service",
            PackagingService(database, artifacts=artifact_service),
        )
        services.register("provenance_service", BuildProvenanceService(database))
        services.register(
            "artifact_verification_service",
            ArtifactVerificationService(database, artifacts=artifact_service),
        )
        services.register(
            "smoke_test_service",
            SmokeTestService(
                database,
                provenance=services.get("provenance_service"),
                artifacts=artifact_service,
                packages=services.get("packaging_service"),
            ),
        )
        services.register(
            "release_candidate_service",
            ReleaseCandidateService(
                database,
                artifacts=artifact_service,
                packages=services.get("packaging_service"),
            ),
        )
        services.register(
            "signing_service",
            SigningService(
                database,
                artifacts=artifact_service,
                provenance=services.get("provenance_service"),
            ),
        )
        services.register(
            "release_approval_service",
            ReleaseApprovalService(
                database,
                candidates=services.get("release_candidate_service"),
                artifacts=artifact_service,
                packages=services.get("packaging_service"),
                provenance=services.get("provenance_service"),
            ),
        )
        services.register(
            "release_manager_service",
            ReleaseManagerService(
                database,
                approvals=services.get("release_approval_service"),
                candidates=services.get("release_candidate_service"),
                artifacts=artifact_service,
                packages=services.get("packaging_service"),
                projects=services.try_get("project_registry_service"),
                provenance=services.get("provenance_service"),
            ),
        )
        services.register(
            "build_release_dashboard_service",
            BuildReleaseDashboardService(database),
        )
        services.register(
            "demo_game_service",
            DemoGameService(
                database,
                verification=services.try_get("verification_service"),
                builds=services.try_get("build_orchestrator"),
                artifacts=services.try_get("artifact_registry_service"),
                releases=services.try_get("release_manager_service"),
                tasks=services.try_get("task_service"),
            ),
        )
        services.register(
            "asset_dashboard_service",
            AssetDashboardService(
                database,
                assets=services.get("asset_service", AssetService),
                generations=services.get("asset_generation_orchestrator", GenerationOrchestrator),
                processing=services.get("asset_processing_pipeline", ProcessingPipelineService),
                quality=services.get("asset_quality_control", QualityControlService),
                licenses=services.get("asset_license_service", LicenseService),
                imports=services.get("asset_import_service", GodotImportService),
                deliveries=services.get("asset_delivery_service", AssetDeliveryService),
                dependencies=services.get("asset_dependency_service", AssetDependencyService),
                recovery=services.get("asset_recovery_service", AssetRecoveryService),
            ),
        )

        await dispatcher.start()
        if settings.environment != "test":
            runner = services.try_get("agent_execution_runner")
            if isinstance(runner, AgentExecutionRunner):
                runner.start()
            # 启动时对有记录的 Agent 实例做一次恢复扫描（此前 recover_all 无生产调用）。
            # 放在受管后台任务里执行，避免拖慢启动；失败只记录日志，不阻断启动。
            start_agent_recovery_sweep(
                task_manager=task_manager,
                services=services,
                logger=logger,
            )

    async def _stop_events() -> None:
        dispatcher = services.try_get("event_dispatcher")
        if isinstance(dispatcher, EventDispatcher):
            await dispatcher.stop()
        runner = services.try_get("agent_execution_runner")
        if isinstance(runner, AgentExecutionRunner):
            await runner.stop()
        task_manager = services.try_get("background_tasks")
        if isinstance(task_manager, BackgroundTaskManager):
            await task_manager.shutdown(timeout=5.0)

    def _init_backup() -> None:
        backup = BackupService(
            settings,
            database=services.get("database", DatabaseService),
            dispatcher=services.try_get("event_dispatcher"),
        )
        services.register("backup", backup)

    async def _init_product() -> None:
        database = services.get("database", DatabaseService)
        backup = services.try_get("backup")
        secret_store = services.try_get("secret_store")

        async def _state_probe() -> dict[str, Any]:
            async with database.session() as session:
                outbox = await session.scalar(text("SELECT COUNT(*) FROM event_outbox"))
                inbox = await session.scalar(text("SELECT COUNT(*) FROM event_inbox"))
            return {
                "outbox": {"status": "OBSERVED", "pending": int(outbox or 0)},
                "inbox": {"status": "OBSERVED", "pending": int(inbox or 0)},
            }

        product_bundle_dir = str(Path(settings.data_dir) / "product" / "bundle")
        installation_service = InstallationService(database, source_dir=product_bundle_dir)
        configuration_service = ProductConfigurationService(database)
        license_service = ProductLicenseService(database)
        diagnostics_service = DiagnosticsService(database, settings.data_dir)
        update_service = UpdateService(
            database,
            secret_store=secret_store,
            package_dir=str(Path(settings.data_dir) / "updates"),
        )
        product_migration_service = ProductMigrationService(
            database, backup_provider=backup, runner=_run_schema_upgrade
        )
        recovery_service = RecoveryService(
            database, backup_provider=backup, state_probe=_state_probe
        )
        privacy_service = PrivacyService(database)
        product_release_service = ProductReleaseService(database)
        product_service = ProductService(
            database, license_service=license_service, diagnostics=diagnostics_service
        )
        await license_service.ensure_development_license()

        services.register("installation_service", installation_service)
        services.register("configuration_service", configuration_service)
        services.register("license_service", license_service)
        services.register("diagnostics_service", diagnostics_service)
        services.register("update_service", update_service)
        services.register("product_migration_service", product_migration_service)
        services.register("recovery_service", recovery_service)
        services.register("privacy_service", privacy_service)
        services.register("product_release_service", product_release_service)
        services.register("product_service", product_service)

    manager.register_startup_step("config", _init_config, timeout=STARTUP_STEP_TIMEOUT)
    manager.register_startup_step(
        "logging",
        _init_logging,
        rollback=flush_logging,
        timeout=STARTUP_STEP_TIMEOUT,
    )
    manager.register_startup_step("errors", validate_error_registry, timeout=1.0)
    manager.register_startup_step(
        "database",
        _init_database,
        rollback=_dispose_database,
        timeout=DATABASE_STARTUP_TIMEOUT,
    )
    manager.register_startup_step(
        "migration",
        _run_migrations,
        timeout=MIGRATION_STARTUP_TIMEOUT,
    )
    manager.register_startup_step(
        "auth",
        _init_auth,
        rollback=_stop_auth,
        timeout=AUTH_STARTUP_TIMEOUT,
    )
    manager.register_startup_step(
        "events",
        _init_events,
        rollback=_stop_events,
        timeout=EVENT_STARTUP_TIMEOUT,
    )
    manager.register_startup_step("backup", _init_backup, timeout=STARTUP_STEP_TIMEOUT)
    manager.register_startup_step("product", _init_product, timeout=STARTUP_STEP_TIMEOUT)

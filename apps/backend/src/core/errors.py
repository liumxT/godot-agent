"""统一错误定义与 HTTP 错误输出（E0-T08）。

对外错误统一结构（见 packages/contracts/errors/error.schema.json）：

    {"error": {"code": "...", "message": "...", "details": {...},
               "retryable": false, "correlation_id": "..."}}

错误码必须是大写蛇形（``^[A-Z][A-Z0-9_]{2,63}$``），且优先使用
``packages/contracts/errors/error-codes.json`` 中登记的错误码。
"""

from __future__ import annotations

import logging
import re
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from core.logging import context_values, get_logger

_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")

# HTTP 层错误码映射：保证 404/405/422 等框架错误与业务错误输出同一结构。
_HTTP_ERROR_CODES: dict[int, str] = {
    400: "INVALID_REQUEST",
    401: "UNAUTHORIZED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION_FAILED",
    503: "DEPENDENCY_UNAVAILABLE",
    504: "TIMEOUT",
}


class AppError(Exception):
    """应用异常基类。子类通过类属性声明错误码、HTTP 状态与可重试性。"""

    code: str = "INTERNAL_ERROR"
    status_code: int = 500
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        code: str | None = None,
        status_code: int | None = None,
        retryable: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}
        self.headers = headers
        if code is not None:
            if not _CODE_PATTERN.match(code):
                raise ValueError(f"错误码必须为大写蛇形: {code}")
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        if retryable is not None:
            self.retryable = retryable


class ConfigError(AppError):
    """配置缺失或非法。启动阶段必须显式失败。"""

    code = "CONFIG_ERROR"
    status_code = 500


class StartupError(AppError):
    """启动装配失败。"""

    code = "STARTUP_ERROR"
    status_code = 500


class LifecycleStateError(AppError):
    """生命周期状态非法或状态迁移不被允许。"""

    code = "LIFECYCLE_STATE_ERROR"
    status_code = 500


class ValidationFailed(AppError):
    """输入未通过校验。"""

    code = "INVALID_REQUEST"
    status_code = 400


class AuthenticationError(AppError):
    """缺少或无效的认证凭证。"""

    code = "UNAUTHORIZED"
    status_code = 401


class AuthRequired(AppError):
    """缺少 Bearer 或 Bootstrap Token。"""

    code = "AUTH_REQUIRED"
    status_code = 401


class AuthInvalid(AppError):
    """客户端或凭证无效。"""

    code = "AUTH_INVALID"
    status_code = 401


class AuthChallengeInvalid(AppError):
    """挑战过期、重复使用或 proof 错误。"""

    code = "AUTH_CHALLENGE_INVALID"
    status_code = 401


class TokenInvalid(AppError):
    """Access Token 无法识别。"""

    code = "TOKEN_INVALID"
    status_code = 401


class TokenExpired(AppError):
    """Access Token 已过期。"""

    code = "TOKEN_EXPIRED"
    status_code = 401


class TokenRevoked(AppError):
    """Access Token 已被撤销或轮换。"""

    code = "TOKEN_REVOKED"
    status_code = 401


class ClientExists(AppError):
    """客户端 ID 已存在。"""

    code = "CLIENT_EXISTS"
    status_code = 409


class SessionInvalid(AppError):
    """Session 无法识别或状态非法。"""

    code = "SESSION_INVALID"
    status_code = 401


class SessionExpired(AppError):
    """Session 已过期。"""

    code = "SESSION_EXPIRED"
    status_code = 401


class SessionRevoked(AppError):
    """Session 已被撤销。"""

    code = "SESSION_REVOKED"
    status_code = 401


class SessionSuspended(AppError):
    """E3：Editor 绑定处于 RECOVERING，受保护操作暂停。"""

    code = "SESSION_SUSPENDED"
    status_code = 409
    retryable = True


class LeaseExpired(AppError):
    """E3：租约不存在或已过期。"""

    code = "LEASE_EXPIRED"
    status_code = 409
    retryable = True


class LeaseRevoked(AppError):
    """E3：租约被撤销。"""

    code = "LEASE_REVOKED"
    status_code = 409


class FencingTokenStale(AppError):
    """E3：携带的 Fencing Token 不是项目最新值。"""

    code = "FENCING_TOKEN_STALE"
    status_code = 409


class SnapshotUnavailable(AppError):
    """E3：没有可用于恢复的有效快照，需要重新采集。"""

    code = "SNAPSHOT_UNAVAILABLE"
    status_code = 404
    retryable = True


class RuntimeUnavailable(AppError):
    """E3：Runtime 身份不可用或未登记项目。"""

    code = "RUNTIME_UNAVAILABLE"
    status_code = 503
    retryable = True


class EventSequenceGap(AppError):
    """E3：事件 sequence 出现不可补齐的断档。"""

    code = "EVENT_SEQUENCE_GAP"
    status_code = 409
    retryable = True


class ProjectAccessDenied(AppError):
    """当前 Session 没有该项目的有效访问。"""

    code = "PROJECT_ACCESS_DENIED"
    status_code = 403


class InvalidStateTransition(AppError):
    """E4：业务对象状态机不允许该迁移。"""

    code = "INVALID_STATE_TRANSITION"
    status_code = 409


class VersionConflict(AppError):
    """E4：乐观锁版本冲突，需要重新读取后重试。"""

    code = "VERSION_CONFLICT"
    status_code = 409
    retryable = True


class DependencyCycle(AppError):
    """E4：任务依赖存在循环。"""

    code = "DEPENDENCY_CYCLE"
    status_code = 409


class ApprovalExpired(AppError):
    """E4：审批已过期，不能继续使用。"""

    code = "APPROVAL_EXPIRED"
    status_code = 409


class ApprovalHashMismatch(AppError):
    """E4：审批绑定的目标哈希与当前内容不一致，必须重新审批。"""

    code = "APPROVAL_HASH_MISMATCH"
    status_code = 409


class ProviderConfigurationInvalid(AppError):
    """E5：Provider 连接配置不完整或非法。"""

    code = "PROVIDER_CONFIGURATION_INVALID"
    status_code = 422


class ProviderNotConfigured(AppError):
    """E5：Provider 缺少可用配置或凭证。"""

    code = "PROVIDER_NOT_CONFIGURED"
    status_code = 409


class ModelUnavailable(AppError):
    """E5：用户指定的模型不可用，必须显式返回原因与替代项。"""

    code = "MODEL_UNAVAILABLE"
    status_code = 409


class ModelCapabilityUnsupported(AppError):
    """E5：模型未验证具备所需能力。"""

    code = "MODEL_CAPABILITY_UNSUPPORTED"
    status_code = 409


class ModelAlreadyRegistered(AppError):
    """E5：同一 Provider 下的模型键已登记。"""

    code = "MODEL_ALREADY_REGISTERED"
    status_code = 409


class ModelCallFailed(AppError):
    """E5：Provider 调用失败；``details`` 中给出分类与请求 ID。"""

    code = "MODEL_CALL_FAILED"
    status_code = 502


class ModelAuthFailed(AppError):
    """模型 Key 无效、过期或无权限。"""

    code = "MODEL_AUTH_ERROR"
    status_code = 502


class ModelRateLimited(AppError):
    """模型调用被 Provider 限流。"""

    code = "MODEL_RATE_LIMITED"
    status_code = 429
    retryable = True


class ModelQuotaExceeded(AppError):
    """模型账户余额或额度不足。"""

    code = "MODEL_QUOTA_EXCEEDED"
    status_code = 402


class ModelRequestUnknown(AppError):
    """E5：请求已发送但结果未知，不能按失败直接重试。"""

    code = "MODEL_REQUEST_UNKNOWN"
    status_code = 409


class PromptVariableInvalid(AppError):
    """E5：Prompt 变量缺少、类型不符或占位符未声明。"""

    code = "PROMPT_VARIABLE_INVALID"
    status_code = 400


class ContextSourceMissing(AppError):
    """E5：Context 装配所需来源不存在，或固定 Context 引用缺失。"""

    code = "CONTEXT_SOURCE_MISSING"
    status_code = 409


class ToolAlreadyRegistered(AppError):
    """E5：同一工具名称的版本已存在。"""

    code = "TOOL_ALREADY_REGISTERED"
    status_code = 409


class ToolSchemaInvalid(AppError):
    """E5：工具输入或输出 Schema 不是合法 JSON Schema。"""

    code = "TOOL_SCHEMA_INVALID"
    status_code = 400


class ToolInputInvalid(AppError):
    """E5：工具输入未通过 Schema 校验。"""

    code = "TOOL_INPUT_INVALID"
    status_code = 400


class ToolOutputInvalid(AppError):
    """E5：工具输出未通过 Schema 校验。"""

    code = "TOOL_OUTPUT_INVALID"
    status_code = 502


class ToolAdapterMissing(AppError):
    """E5：没有可执行该工具的 Adapter。"""

    code = "TOOL_ADAPTER_MISSING"
    status_code = 502


class ResourceLockConflict(AppError):
    """E5：目标资源已被其他持有者锁定，或锁类型不兼容。"""

    code = "RESOURCE_LOCK_CONFLICT"
    status_code = 409


class ResourceLockExpired(AppError):
    """E5：资源锁已过期或已释放，必须重新获取。"""

    code = "RESOURCE_LOCK_EXPIRED"
    status_code = 409


class EditorNotConnected(AppError):
    """E5：目标 Editor Session 没有活动的桥接连接。"""

    code = "EDITOR_NOT_CONNECTED"
    status_code = 409
    retryable = True


class EditorCommandTimeout(AppError):
    """E5：编辑器命令已发送但未在期限内返回结果。"""

    code = "EDITOR_COMMAND_TIMEOUT"
    status_code = 504


class RequestTooLarge(AppError):
    """请求体超过大小限制。"""

    code = "REQUEST_TOO_LARGE"
    status_code = 413


class RequestTimeout(AppError):
    """请求处理超过时限。"""

    code = "REQUEST_TIMEOUT"
    status_code = 504
    retryable = True


class RateLimited(AppError):
    """触发限流，应退避后重试。"""

    code = "RATE_LIMITED"
    status_code = 429
    retryable = True


class AuditFailed(AppError):
    """审计写入失败，敏感操作按 fail-closed 拒绝。"""

    code = "AUDIT_FAILED"
    status_code = 503
    retryable = True


class PermissionDenied(AppError):
    """已认证但无权执行该操作。"""

    code = "PERMISSION_DENIED"
    status_code = 403


class NotFoundError(AppError):
    """目标资源不存在。"""

    code = "NOT_FOUND"
    status_code = 404


class OperationTimeout(AppError):
    """操作超时，可按策略重试。"""

    code = "TIMEOUT"
    status_code = 504
    retryable = True


class ShutdownTimeout(OperationTimeout):
    """关闭超时；仅在本地生命周期流程中使用。"""

    code = "SHUTDOWN_TIMEOUT"


class DatabaseError(AppError):
    """数据库不可用或数据完整性错误。"""

    code = "DATABASE_UNAVAILABLE"
    status_code = 503
    retryable = True


class InfrastructureError(AppError):
    """基础设施层失败（文件、事件、凭证库等）。"""

    code = "INFRASTRUCTURE_ERROR"
    status_code = 500


class MigrationError(AppError):
    """数据库迁移失败。"""

    code = "MIGRATION_FAILED"
    status_code = 500


class BackupError(AppError):
    """备份或恢复失败。"""

    code = "BACKUP_FAILED"
    status_code = 500


class AgentDefinitionInvalid(AppError):
    """Agent Definition 内容不合法或引用不可用。"""

    code = "AGENT_DEFINITION_INVALID"
    status_code = 422


class AgentVersionImmutable(AppError):
    """已发布版本不可修改，或版本重复发布。"""

    code = "AGENT_VERSION_IMMUTABLE"
    status_code = 409


class AgentCapabilityUnsupported(AppError):
    """Agent 能力声明不受支持。"""

    code = "AGENT_CAPABILITY_UNSUPPORTED"
    status_code = 422


class AgentStateInvalid(AppError):
    """Agent Instance / Execution 当前状态不允许该操作。"""

    code = "AGENT_STATE_INVALID"
    status_code = 409


class AgentLoopSpawnFailed(AppError):
    """Agent 执行循环任务创建失败；Instance 可能短暂停留在 RUNNING。"""

    code = "AGENT_LOOP_SPAWN_FAILED"
    status_code = 500
    retryable = True


class AgentBudgetExceeded(AppError):
    """Agent 运行预算已耗尽。"""

    code = "AGENT_BUDGET_EXCEEDED"
    status_code = 409


class AgentActionInvalid(AppError):
    """模型返回的结构化动作不可解析或不被允许。"""

    code = "AGENT_ACTION_INVALID"
    status_code = 422


class AgentPermissionDenied(AppError):
    """Agent 权限上限或任务授权拒绝该操作。"""

    code = "AGENT_PERMISSION_DENIED"
    status_code = 403


class AgentRecoveryRequired(AppError):
    """存在未知状态，必须先完成恢复检查。"""

    code = "AGENT_RECOVERY_REQUIRED"
    status_code = 409


class AgentTeamInvalid(AppError):
    """Agent Team 绑定或状态不合法。"""

    code = "AGENT_TEAM_INVALID"
    status_code = 422


class AgentAssignmentInvalid(AppError):
    """Assignment 绑定、依赖或内容不合法。"""

    code = "AGENT_ASSIGNMENT_INVALID"
    status_code = 422


class AgentAssignmentUnauthorized(AppError):
    """Assignment 不是由 Orchestrator 授权创建。"""

    code = "AGENT_ASSIGNMENT_UNAUTHORIZED"
    status_code = 403


class AgentHandoffInvalid(AppError):
    """Handoff 类型、来源或 payload 不合法。"""

    code = "AGENT_HANDOFF_INVALID"
    status_code = 422


class AgentCollaborationInvalid(AppError):
    """Collaboration 参与者或目标不合法。"""

    code = "AGENT_COLLABORATION_INVALID"
    status_code = 422


class AgentContextInvalid(AppError):
    """共享 Context 的范围、版本或内容不合法。"""

    code = "AGENT_CONTEXT_INVALID"
    status_code = 422


class AgentContextStale(AppError):
    """Agent 使用了过期 Context，且策略要求暂停或重新分析。"""

    code = "AGENT_CONTEXT_STALE"
    status_code = 409


class AgentMessageInvalid(AppError):
    """Agent 消息的发送者、接收者、类型或内容不合法。"""

    code = "AGENT_MESSAGE_INVALID"
    status_code = 422


class AgentReviewInvalid(AppError):
    """Review 类型、审查人独立性或评审结果不合法。"""

    code = "AGENT_REVIEW_INVALID"
    status_code = 422


class AgentResourceConflict(AppError):
    """资源访问与现有锁冲突，必须串行或等待释放。"""

    code = "AGENT_RESOURCE_CONFLICT"
    status_code = 409
    retryable = True


class AgentResourceLockInvalid(AppError):
    """资源锁不存在、已释放或 Fencing Token 过期。"""

    code = "AGENT_RESOURCE_LOCK_INVALID"
    status_code = 409


class AgentConflictInvalid(AppError):
    """冲突记录的类型、状态或解决策略不合法。"""

    code = "AGENT_CONFLICT_INVALID"
    status_code = 422


class AgentDecompositionInvalid(AppError):
    """任务分解未覆盖原始验收标准或依赖不合法。"""

    code = "AGENT_DECOMPOSITION_INVALID"
    status_code = 422


class AgentOrchestrationInvalid(AppError):
    """编排请求与 Task/Attempt 状态不兼容。"""

    code = "AGENT_ORCHESTRATION_INVALID"
    status_code = 422


class AgentOrchestrationUnauthorized(AppError):
    """编排请求没有得到 Task System 授权。"""

    code = "AGENT_ORCHESTRATION_UNAUTHORIZED"
    status_code = 403


class AssetStateInvalid(AppError):
    """E8：资产或资产生命周期不允许该状态迁移。"""

    code = "ASSET_STATE_INVALID"
    status_code = 409


class AssetVersionImmutable(AppError):
    """E8：已创建版本的内容不可修改。"""

    code = "ASSET_VERSION_IMMUTABLE"
    status_code = 409


class AssetBriefInvalid(AppError):
    """E8：Asset Brief 缺少必要规格或内容非法。"""

    code = "ASSET_BRIEF_INVALID"
    status_code = 422


class AssetGenerationInvalid(AppError):
    """E8：生成请求与 Brief、Provider 能力或状态不兼容。"""

    code = "ASSET_GENERATION_INVALID"
    status_code = 422


class AssetGenerationUnknown(AppError):
    """E8：生成任务结果不确定，禁止盲目重试。"""

    code = "ASSET_GENERATION_UNKNOWN"
    status_code = 409


class AssetProcessingInvalid(AppError):
    """E8：处理图、处理器参数或任务状态不合法。"""

    code = "ASSET_PROCESSING_INVALID"
    status_code = 422


class AssetQualityInvalid(AppError):
    """E8：质量审核类型、结果或状态不合法。"""

    code = "ASSET_QUALITY_INVALID"
    status_code = 422


class AssetLicenseInvalid(AppError):
    """E8：授权记录、凭证或状态不合法。"""

    code = "ASSET_LICENSE_INVALID"
    status_code = 422


class AssetImportInvalid(AppError):
    """E8：导入目标、证据或状态不合法。"""

    code = "ASSET_IMPORT_INVALID"
    status_code = 422


class AssetDependencyInvalid(AppError):
    """E8：资产依赖记录或引用关系不合法。"""

    code = "ASSET_DEPENDENCY_INVALID"
    status_code = 422


class AssetDeliveryBlocked(AppError):
    """E8：质量、License、审批或导入门禁未通过，不能交付。"""

    code = "ASSET_DELIVERY_BLOCKED"
    status_code = 409


class AssetPathInvalid(AppError):
    """E8：资产内部路径非法或试图越界。"""

    code = "ASSET_PATH_INVALID"
    status_code = 400


class AssetStorageError(AppError):
    """E8：资产文件系统读写失败。"""

    code = "ASSET_STORAGE_ERROR"
    status_code = 500
    retryable = True


class AssetRecoveryRequired(AppError):
    """E8：存在 UNKNOWN 状态，必须先完成状态核对。"""

    code = "ASSET_RECOVERY_REQUIRED"
    status_code = 409


class VerificationStateInvalid(AppError):
    """E9：验证对象当前状态不允许该操作或迁移。"""

    code = "VERIFICATION_STATE_INVALID"
    status_code = 409


class VerificationPlanInvalid(AppError):
    """E9：验证计划缺少层次、目标或策略不合法。"""

    code = "VERIFICATION_PLAN_INVALID"
    status_code = 422


class VerificationResultInvalid(AppError):
    """E9：验证结果类型、证据或置信度不合法。"""

    code = "VERIFICATION_RESULT_INVALID"
    status_code = 422


class VerificationEvidenceInvalid(AppError):
    """E9：证据缺少来源、哈希或来源不可追溯。"""

    code = "VERIFICATION_EVIDENCE_INVALID"
    status_code = 422


class VerificationEvidenceStale(AppError):
    """E9：证据已失效，不能作为通过依据。"""

    code = "VERIFICATION_EVIDENCE_STALE"
    status_code = 409


class VerificationRequirementUntraceable(AppError):
    """E9：正式需求缺少验收标准或测试追踪。"""

    code = "VERIFICATION_REQUIREMENT_UNTRACEABLE"
    status_code = 422


class VerificationCampaignNotComplete(AppError):
    """E9：活动尚未完成，不能进入质量门禁或 Phase Review。"""

    code = "VERIFICATION_CAMPAIGN_NOT_COMPLETE"
    status_code = 409


class QualityGateBlocked(AppError):
    """E9：质量门禁未通过，禁止推进阶段。"""

    code = "QUALITY_GATE_BLOCKED"
    status_code = 409


class QualityGateInvalid(AppError):
    """E9：门禁规则或评估输入不合法。"""

    code = "QUALITY_GATE_INVALID"
    status_code = 422


class DefectStateInvalid(AppError):
    """E9：缺陷当前状态不允许该迁移。"""

    code = "DEFECT_STATE_INVALID"
    status_code = 409


class DefectInvalid(AppError):
    """E9：缺陷内容、严重级别或复现步骤不合法。"""

    code = "DEFECT_INVALID"
    status_code = 422


class PhaseReviewInvalid(AppError):
    """E9：Phase Review 结论、验收人或状态不合法。"""

    code = "PHASE_REVIEW_INVALID"
    status_code = 422


class BuildStateInvalid(AppError):
    """E10：构建对象当前状态不允许该操作或迁移。"""

    code = "BUILD_STATE_INVALID"
    status_code = 409


class BuildConfigurationInvalid(AppError):
    """E10：构建配置字段、平台、预算或环境变量白名单不合法。"""

    code = "BUILD_CONFIGURATION_INVALID"
    status_code = 422


class ExportPresetInvalid(AppError):
    """E10：Export Preset 缺失、平台不匹配或模板不可用。"""

    code = "EXPORT_PRESET_INVALID"
    status_code = 422


class BuildEnvironmentNotReady(AppError):
    """E10：构建环境未就绪或有阻断项，禁止启动构建。"""

    code = "BUILD_ENVIRONMENT_NOT_READY"
    status_code = 409


class BuildPathInvalid(AppError):
    """E10：构建路径逃逸或不符合白名单限制。"""

    code = "BUILD_PATH_INVALID"
    status_code = 422


class BuildExecutorError(AppError):
    """E10：受控构建执行器启动或监控失败。"""

    code = "BUILD_EXECUTOR_ERROR"
    status_code = 502


class ArtifactImmutable(AppError):
    """E10：已注册 Artifact 内容不可修改，必须生成新版本。"""

    code = "ARTIFACT_IMMUTABLE"
    status_code = 409


class ArtifactHashMismatch(AppError):
    """E10：制品内容哈希与登记值不一致，禁止交付。"""

    code = "ARTIFACT_HASH_MISMATCH"
    status_code = 409


class ArtifactVerificationInvalid(AppError):
    """E10：制品验证请求或结果不合法。"""

    code = "ARTIFACT_VERIFICATION_INVALID"
    status_code = 422


class PackageInvalid(AppError):
    """E10：交付包内容、策略或清单不合法。"""

    code = "PACKAGE_INVALID"
    status_code = 422


class ReleaseCandidateInvalid(AppError):
    """E10：发布候选缺依赖、快照或版本号不合法。"""

    code = "RELEASE_CANDIDATE_INVALID"
    status_code = 422


class ReleaseCandidateNotReady(AppError):
    """E10：发布候选未满足门禁，不能进入审批或发布。"""

    code = "RELEASE_CANDIDATE_NOT_READY"
    status_code = 409


class ReleaseApprovalRequired(AppError):
    """E10：缺少有效发布审批，禁止正式发布。"""

    code = "RELEASE_APPROVAL_REQUIRED"
    status_code = 409


class ReleaseApprovalMismatch(AppError):
    """E10：审批绑定的制品/清单/版本与当前内容不一致。"""

    code = "RELEASE_APPROVAL_MISMATCH"
    status_code = 409


class SigningInvalid(AppError):
    """E10：签名配置、凭证引用或签名对象不合法。"""

    code = "SIGNING_INVALID"
    status_code = 422


class SigningUnknown(AppError):
    """E10：签名结果不明确，必须先核对再决定是否重试。"""

    code = "SIGNING_UNKNOWN"
    status_code = 409


class ReleaseStateInvalid(AppError):
    """E10：发布对象当前状态不允许该操作或迁移。"""

    code = "RELEASE_STATE_INVALID"
    status_code = 409


class DistributionInvalid(AppError):
    """E10：分发目标、渠道能力或交付操作不合法。"""

    code = "DISTRIBUTION_INVALID"
    status_code = 422


class BuildRecoveryRequired(AppError):
    """E10：存在 UNKNOWN 状态，必须先完成状态核对。"""

    code = "BUILD_RECOVERY_REQUIRED"
    status_code = 409


def iter_error_types() -> list[type[AppError]]:
    """返回 AppError 及其全部子类，用于错误码登记检查。"""

    found: list[type[AppError]] = [AppError]
    pending = list(AppError.__subclasses__())
    while pending:
        current = pending.pop()
        found.append(current)
        pending.extend(current.__subclasses__())
    return found


def validate_error_registry() -> None:
    """启动时校验异常类声明，避免非法错误码进入运行期。"""

    problems: list[str] = []
    for error_type in iter_error_types():
        code = error_type.code
        if not _CODE_PATTERN.match(code):
            problems.append(f"{error_type.__name__}: {code}")
    if problems:
        raise StartupError(
            "错误码登记非法",
            details={"errors": problems, "pattern": _CODE_PATTERN.pattern},
        )


def error_payload(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    *,
    retryable: bool = False,
    correlation_id: str | None = None,
) -> dict[str, Any]:
    resolved_id = correlation_id or context_values().get("correlation_id") or uuid4().hex
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
            "retryable": retryable,
            "correlation_id": resolved_id,
        }
    }


def install_exception_handlers(app: FastAPI) -> None:
    """注册统一异常处理，避免不同接口返回不同错误结构。"""

    @app.exception_handler(StarletteHTTPException)
    async def _handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        status_code = exc.status_code
        code = _HTTP_ERROR_CODES.get(status_code, "INVALID_REQUEST")
        get_logger("backend.error").log(
            logging.WARNING if status_code < 500 else logging.ERROR,
            "http_error",
            extra={
                "component": "errors",
                "event": "http_error",
                "route": request.url.path,
                "error_code": code,
            },
        )
        return JSONResponse(
            status_code=status_code,
            content=error_payload(
                code,
                str(exc.detail),
                correlation_id=getattr(request.state, "correlation_id", None),
            ),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = [
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "type": error.get("type", ""),
                "msg": error.get("msg", ""),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=error_payload(
                "VALIDATION_FAILED",
                "请求参数校验失败",
                {"errors": errors},
                correlation_id=getattr(request.state, "correlation_id", None),
            ),
        )

    @app.exception_handler(AppError)
    async def _handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        level = logging.WARNING if exc.status_code < 500 else logging.ERROR
        get_logger("backend.error").log(
            level,
            "app_error",
            extra={
                "component": "errors",
                "event": "app_error",
                "route": request.url.path,
                "error_code": exc.code,
            },
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=error_payload(
                exc.code,
                exc.message,
                exc.details,
                retryable=exc.retryable,
                correlation_id=getattr(request.state, "correlation_id", None),
            ),
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        get_logger("backend.error").exception(
            "unhandled_exception",
            extra={
                "component": "errors",
                "event": "unhandled_exception",
                "route": request.url.path,
                "error_code": "INTERNAL_ERROR",
            },
        )
        return JSONResponse(
            status_code=500,
            content=error_payload(
                "INTERNAL_ERROR",
                "服务器内部错误",
                correlation_id=getattr(request.state, "correlation_id", None),
            ),
        )

"""Backend Shutdown 的结构化结果报告（E13-B03-01）。

报告只保存可序列化的安全字段：不包含异常对象、traceback 或异常原文，
避免泄露连接串、Token 等敏感信息。原始异常仍由调用方按内部日志策略记录。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any


class ShutdownStepStatus(str, Enum):
    """单个关闭步骤的执行结果。"""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    SKIPPED = "SKIPPED"


class ShutdownOverallStatus(str, Enum):
    """关闭流程整体结论。"""

    SUCCESS = "SUCCESS"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    INCOMPLETE = "INCOMPLETE"


# 数据库 Dispose 被关闭门控阻断的稳定错误码（E13-B03-03-2）。
# 这两个错误码的步骤失败必须聚合为 INCOMPLETE，不能误报为 SUCCESS。
DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS = "DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS"
DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE = "DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE"
DB_DISPOSE_BLOCKED_CODES = frozenset(
    {DB_DISPOSE_BLOCKED_BY_ACTIVE_TASKS, DB_DISPOSE_BLOCKED_BY_UNKNOWN_TASK_STATE}
)


@dataclass(frozen=True, slots=True)
class ShutdownStepResult:
    """单个步骤的安全结果记录。"""

    name: str
    status: ShutdownStepStatus
    duration_ms: int
    error_code: str | None = None
    error_type: str | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status.value,
            "duration_ms": self.duration_ms,
            "error_code": self.error_code,
            "error_type": self.error_type,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class ShutdownTaskFailure:
    """后台任务在关闭期间的失败/超时汇总（安全字段，不含异常原文）。"""

    task_name: str
    failure_type: str
    error_code: str
    message: str
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_name": self.task_name,
            "failure_type": self.failure_type,
            "error_code": self.error_code,
            "message": self.message,
            "timed_out": self.timed_out,
        }


@dataclass(frozen=True, slots=True)
class ShutdownReport:
    """一次 Backend Shutdown 的不可变结果报告。"""

    overall_status: ShutdownOverallStatus
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    steps: tuple[ShutdownStepResult, ...] = ()
    incomplete: bool = False
    cancellation_requested: bool = False
    task_failures: tuple[ShutdownTaskFailure, ...] = ()

    @property
    def failed_steps(self) -> tuple[ShutdownStepResult, ...]:
        return tuple(step for step in self.steps if step.status is ShutdownStepStatus.FAILED)

    @property
    def timed_out_steps(self) -> tuple[ShutdownStepResult, ...]:
        return tuple(step for step in self.steps if step.status is ShutdownStepStatus.TIMEOUT)

    @property
    def skipped_steps(self) -> tuple[ShutdownStepResult, ...]:
        return tuple(step for step in self.steps if step.status is ShutdownStepStatus.SKIPPED)

    @property
    def failed_task_count(self) -> int:
        return sum(1 for failure in self.task_failures if not failure.timed_out)

    @property
    def timed_out_task_count(self) -> int:
        return sum(1 for failure in self.task_failures if failure.timed_out)

    @property
    def succeeded(self) -> bool:
        return self.overall_status is ShutdownOverallStatus.SUCCESS

    @property
    def degraded(self) -> bool:
        """关闭是否非全绿；正常关闭为 False，供健康/日志/诊断输出标记。"""

        return not self.succeeded

    def to_dict(self) -> dict[str, Any]:
        return {
            "overall_status": self.overall_status.value,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "duration_ms": self.duration_ms,
            "steps": [step.to_dict() for step in self.steps],
            "failed_steps": [step.name for step in self.failed_steps],
            "timed_out_steps": [step.name for step in self.timed_out_steps],
            "skipped_steps": [step.name for step in self.skipped_steps],
            "incomplete": self.incomplete,
            "cancellation_requested": self.cancellation_requested,
            "task_failures": [failure.to_dict() for failure in self.task_failures],
            "failed_task_count": self.failed_task_count,
            "timed_out_task_count": self.timed_out_task_count,
        }


def utc_now() -> datetime:
    return datetime.now(UTC)


def overall_status(
    steps: tuple[ShutdownStepResult, ...],
    *,
    incomplete: bool,
    task_failures: tuple[ShutdownTaskFailure, ...] = (),
) -> ShutdownOverallStatus:
    """按语义聚合整体状态：未完成优先，其次部分失败，最后成功。"""

    if incomplete:
        return ShutdownOverallStatus.INCOMPLETE
    if task_failures:
        return ShutdownOverallStatus.PARTIAL_FAILURE
    if any(
        step.status in (ShutdownStepStatus.FAILED, ShutdownStepStatus.TIMEOUT) for step in steps
    ):
        return ShutdownOverallStatus.PARTIAL_FAILURE
    return ShutdownOverallStatus.SUCCESS


def safe_error_fields(exc: BaseException) -> tuple[str, str, str]:
    """返回（稳定错误码, 异常类型, 安全摘要），不包含异常原文。"""

    from core.errors import AppError

    if isinstance(exc, AppError):
        return exc.code, type(exc).__name__, exc.message[:200]
    return "INTERNAL_ERROR", type(exc).__name__, "步骤执行失败（内部错误）"

"""生命周期管理器（E1-T01）。

负责有序启动、失败回滚、优雅关闭与关闭超时：

- 启动步骤按注册顺序执行，任一步失败按已执行步骤逆序回滚；
- 关闭步骤按注册顺序执行，单个步骤失败记录日志后继续；
- 重复关闭幂等；关闭超时记录 ``SHUTDOWN_TIMEOUT`` 并强制进入 ``STOPPED``；
- 信号处理由 uvicorn 负责，本模块不注册信号。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from core.errors import AppError, LifecycleStateError, StartupError
from core.lifecycle.report import (
    DB_DISPOSE_BLOCKED_CODES,
    ShutdownReport,
    ShutdownStepResult,
    ShutdownStepStatus,
    ShutdownTaskFailure,
    overall_status,
    safe_error_fields,
    utc_now,
)
from core.lifecycle.states import LifecycleState, can_transition
from core.logging import get_logger, log_event

StepAction = Callable[[], Awaitable[None] | None]


def _format_step_summary(steps: tuple[ShutdownStepResult, ...]) -> str | None:
    """把步骤名称与稳定错误码压成单行汇总，便于日志检索。"""

    if not steps:
        return None
    return ", ".join(f"{step.name}({step.error_code or step.status.value})" for step in steps)


@dataclass(frozen=True)
class LifecycleStep:
    name: str
    action: StepAction
    rollback: StepAction | None = None
    timeout: float | None = None


class LifecycleManager:
    def __init__(
        self,
        *,
        shutdown_timeout: float = 10.0,
        logger: logging.Logger | None = None,
    ) -> None:
        self._state = LifecycleState.CREATED
        self._shutdown_timeout = shutdown_timeout
        self._logger = logger or get_logger("backend.lifecycle")
        self._startup_steps: list[LifecycleStep] = []
        self._shutdown_steps: list[LifecycleStep] = []
        self._started_at: datetime | None = None
        self._last_shutdown_report: ShutdownReport | None = None
        self._task_failure_collector: Callable[[], tuple[ShutdownTaskFailure, ...]] | None = None
        # 记录关闭流程是否曾被外部取消：取消不吞掉、不强制 STOPPED，
        # 保留 STOPPING 以便后续 Shutdown 重试，并在最终报告中如实标注。
        self._shutdown_cancelled = False
        # 串行化并发 Shutdown：后到者等待首个请求完成后复用同一份报告，
        # 避免关闭步骤（含数据库 Dispose）被并发重复执行。
        self._shutdown_lock = asyncio.Lock()

    def set_shutdown_task_collector(
        self, collector: Callable[[], tuple[ShutdownTaskFailure, ...]]
    ) -> None:
        """注册后台任务失败快照；在关闭步骤执行完毕、报告冻结之前调用。"""

        self._task_failure_collector = collector

    def _collect_task_failures(self) -> tuple[ShutdownTaskFailure, ...]:
        """读取后台任务失败快照，按任务与失败事件去重。"""

        if self._task_failure_collector is None:
            return ()
        try:
            collected = self._task_failure_collector()
        except Exception:
            self._logger.exception("shutdown task failure collector failed")
            return ()
        seen: set[tuple[str, str, str, bool]] = set()
        unique: list[ShutdownTaskFailure] = []
        for failure in collected:
            key = (failure.task_name, failure.failure_type, failure.error_code, failure.timed_out)
            if key in seen:
                continue
            seen.add(key)
            unique.append(failure)
        return tuple(unique)

    @property
    def state(self) -> LifecycleState:
        return self._state

    @property
    def last_shutdown_report(self) -> ShutdownReport | None:
        """最近一次关闭报告；未关闭过或关闭被取消且尚未重试时为 None。"""

        return self._last_shutdown_report

    @property
    def shutdown_cancelled(self) -> bool:
        """关闭流程是否曾被外部取消；供调用方判断是否需要重试。"""

        return self._shutdown_cancelled

    @property
    def started_at(self) -> datetime | None:
        return self._started_at

    def register_startup_step(
        self,
        name: str,
        action: StepAction,
        *,
        rollback: StepAction | None = None,
        timeout: float | None = None,
    ) -> None:
        self._ensure_registerable()
        self._startup_steps.append(LifecycleStep(name, action, rollback, timeout))

    def register_shutdown_step(
        self,
        name: str,
        action: StepAction,
        *,
        timeout: float | None = None,
    ) -> None:
        self._ensure_registerable()
        self._shutdown_steps.append(LifecycleStep(name, action, timeout=timeout))

    async def startup(self) -> None:
        """按注册顺序启动；失败时回滚并抛出 StartupError。"""

        if self._state is not LifecycleState.CREATED:
            raise LifecycleStateError(
                "应用已启动或已关闭，不能重复启动",
                details={"state": self._state.value},
            )

        self._transition(LifecycleState.INITIALIZING)
        log_event(self._logger, logging.INFO, "lifecycle_startup_begin", component="lifecycle")

        executed: list[LifecycleStep] = []
        current: LifecycleStep | None = None
        try:
            for step in self._startup_steps:
                current = step
                await self._run(step)
                executed.append(step)
            self._transition(LifecycleState.STARTING)
            self._transition(LifecycleState.RUNNING)
        except Exception as exc:
            await self._rollback(executed)
            self._force_state(LifecycleState.FAILED)
            log_event(
                self._logger,
                logging.ERROR,
                "lifecycle_startup_failed",
                f"启动失败，步骤 {current.name if current else 'unknown'}",
                component="lifecycle",
                error_code=exc.code if isinstance(exc, AppError) else "STARTUP_ERROR",
            )
            if isinstance(exc, AppError):
                # 保留领域错误码（如 MIGRATION_FAILED / CONFIG_ERROR），
                # 仅包装未分类异常为 STARTUP_ERROR
                raise
            raise StartupError(
                "应用启动失败",
                details={
                    "step": current.name if current else "",
                    "reason": str(exc),
                },
            ) from exc

        self._started_at = datetime.now(UTC)
        log_event(self._logger, logging.INFO, "lifecycle_running", component="lifecycle")

    async def shutdown(self) -> ShutdownReport:
        """优雅关闭并返回结构化报告；重复或并发调用返回同一份最终报告。

        外部取消（如进程收到第二次信号导致等待被取消）不会被静默吞掉：
        标志位记录后继续向调用方传播 ``CancelledError``；状态保持 ``STOPPING``，
        后续调用可重试同一批关闭步骤，重试成功后报告会带
        ``cancellation_requested=True`` 如实标注历史取消。
        """

        async with self._shutdown_lock:
            if self._last_shutdown_report is not None:
                return self._last_shutdown_report
            try:
                report = await self._shutdown_locked()
            except asyncio.CancelledError:
                self._shutdown_cancelled = True
                log_event(
                    self._logger,
                    logging.WARNING,
                    "lifecycle_shutdown_cancelled",
                    "关闭流程被外部取消，未生成最终报告，可重试",
                    component="lifecycle",
                    error_code="SHUTDOWN_CANCELLED",
                )
                raise
            self._shutdown_cancelled = False
            return report

    async def _shutdown_locked(self) -> ShutdownReport:
        started_at = utc_now()
        clock = asyncio.get_running_loop().time
        started = clock()

        if self._state is LifecycleState.STOPPED:
            return self._finalize_report(started_at, started, (), incomplete=False)
        if self._state is LifecycleState.CREATED:
            self._transition(LifecycleState.STOPPED)
            return self._finalize_report(started_at, started, (), incomplete=False)
        if self._state is LifecycleState.FAILED:
            self._force_state(LifecycleState.STOPPED)
            return self._finalize_report(started_at, started, (), incomplete=False)

        if self._state is not LifecycleState.STOPPING:
            # 取消后状态保留在 STOPPING：重试时不得重复迁移（STOPPING->STOPPING 非法），
            # 直接继续执行剩余关闭步骤。
            self._transition(LifecycleState.STOPPING)
        log_event(self._logger, logging.INFO, "lifecycle_shutdown_begin", component="lifecycle")

        results: list[ShutdownStepResult] = []
        remaining = self._shutdown_timeout
        incomplete = False

        for index, step in enumerate(self._shutdown_steps):
            if remaining <= 0:
                # 全局预算耗尽：当前及后续步骤均未执行。
                results.extend(
                    ShutdownStepResult(s.name, ShutdownStepStatus.SKIPPED, 0)
                    for s in self._shutdown_steps[index:]
                )
                incomplete = True
                self._log_global_timeout()
                break

            step_started = clock()
            global_limited = step.timeout is None or remaining < step.timeout
            effective = remaining if global_limited else step.timeout
            try:
                async with asyncio.timeout(effective):
                    await self._invoke(step.action)
            except TimeoutError:
                code = "SHUTDOWN_TIMEOUT" if global_limited else "STEP_TIMEOUT"
                results.append(
                    ShutdownStepResult(
                        name=step.name,
                        status=ShutdownStepStatus.TIMEOUT,
                        duration_ms=int((clock() - step_started) * 1000),
                        error_code=code,
                        error_type="TimeoutError",
                        message="步骤执行超时",
                    )
                )
                log_event(
                    self._logger,
                    logging.ERROR,
                    "lifecycle_shutdown_step_failed",
                    f"关闭步骤超时: {step.name}",
                    component="lifecycle",
                    error_code=code,
                    error_type="TimeoutError",
                )
                if global_limited:
                    # 全局超时：未执行步骤标记 SKIPPED，流程提前终止。
                    results.extend(
                        ShutdownStepResult(s.name, ShutdownStepStatus.SKIPPED, 0)
                        for s in self._shutdown_steps[index + 1 :]
                    )
                    incomplete = True
                    self._log_global_timeout()
                    remaining = 0
                    break
            except Exception as exc:  # noqa: BLE001 - 单个关闭步骤失败不能阻断其余清理
                code, error_type, message = safe_error_fields(exc)
                results.append(
                    ShutdownStepResult(
                        name=step.name,
                        status=ShutdownStepStatus.FAILED,
                        duration_ms=int((clock() - step_started) * 1000),
                        error_code=code,
                        error_type=error_type,
                        message=message,
                    )
                )
                log_event(
                    self._logger,
                    logging.ERROR,
                    "lifecycle_shutdown_step_failed",
                    f"关闭步骤失败: {step.name}",
                    component="lifecycle",
                    error_code=code,
                    error_type=error_type,
                )
                self._logger.debug("shutdown step %s failed: %s", step.name, exc)
            else:
                results.append(
                    ShutdownStepResult(
                        name=step.name,
                        status=ShutdownStepStatus.SUCCESS,
                        duration_ms=int((clock() - step_started) * 1000),
                    )
                )
                self._logger.debug("shutdown step %s succeeded", step.name)
            finally:
                remaining -= clock() - step_started

        # 步骤全部执行（或提前终止）后再快照后台任务失败，
        # 确保收集时机晚于任务停止流程、早于报告冻结。
        task_failures = self._collect_task_failures()
        if any(failure.timed_out for failure in task_failures):
            incomplete = True
        # 数据库 Dispose 门控阻断（活跃任务 / 状态未知）意味着关闭未完成，
        # 不能仅作为普通步骤失败聚合为 PARTIAL_FAILURE。
        if any(
            step.error_code in DB_DISPOSE_BLOCKED_CODES
            for step in results
            if step.status is ShutdownStepStatus.FAILED
        ):
            incomplete = True

        self._force_state(LifecycleState.STOPPED)
        report = self._finalize_report(
            started_at,
            started,
            tuple(results),
            incomplete=incomplete,
            task_failures=task_failures,
        )
        log_event(
            self._logger,
            logging.INFO,
            "lifecycle_stopped",
            component="lifecycle",
            overall_status=report.overall_status.value,
            failed_steps=len(report.failed_steps),
            timed_out_steps=len(report.timed_out_steps),
            skipped_steps=len(report.skipped_steps),
            failed_task_count=report.failed_task_count,
            timed_out_task_count=report.timed_out_task_count,
        )
        if report.degraded:
            self._log_degraded(report)
        return report

    def _log_degraded(self, report: ShutdownReport) -> None:
        """关闭未全绿时输出带失败步骤名称与错误码的告警事件。

        正常关闭不会产生该事件，便于日志/告警侧用单一标记识别关闭降级。
        """

        parts = [f"关闭未完全成功（{report.overall_status.value}）"]
        if report.failed_steps:
            parts.append(f"失败步骤: {_format_step_summary(report.failed_steps)}")
        if report.timed_out_steps:
            parts.append(f"超时步骤: {_format_step_summary(report.timed_out_steps)}")
        if report.skipped_steps:
            parts.append("跳过步骤: " + ", ".join(step.name for step in report.skipped_steps))
        if report.task_failures:
            parts.append(
                "后台任务: "
                + ", ".join(
                    f"{failure.task_name}({failure.error_code})" for failure in report.task_failures
                )
            )
        log_event(
            self._logger,
            logging.ERROR,
            "shutdown_degraded",
            "；".join(parts),
            component="lifecycle",
            error_code="SHUTDOWN_DEGRADED",
            overall_status=report.overall_status.value,
            incomplete=report.incomplete,
            failed_step_summary=_format_step_summary(report.failed_steps),
            timed_out_step_summary=_format_step_summary(report.timed_out_steps),
            skipped_step_names=", ".join(step.name for step in report.skipped_steps) or None,
            failed_task_count=report.failed_task_count,
            timed_out_task_count=report.timed_out_task_count,
        )

    def _log_global_timeout(self) -> None:
        log_event(
            self._logger,
            logging.ERROR,
            "shutdown_timeout",
            f"关闭超时（>{self._shutdown_timeout}s），强制停止",
            component="lifecycle",
            error_code="SHUTDOWN_TIMEOUT",
        )

    def _finalize_report(
        self,
        started_at: datetime,
        started: float,
        steps: tuple[ShutdownStepResult, ...],
        *,
        incomplete: bool,
        task_failures: tuple[ShutdownTaskFailure, ...] = (),
    ) -> ShutdownReport:
        report = ShutdownReport(
            overall_status=overall_status(
                steps, incomplete=incomplete, task_failures=task_failures
            ),
            started_at=started_at,
            finished_at=utc_now(),
            duration_ms=int((asyncio.get_running_loop().time() - started) * 1000),
            steps=steps,
            incomplete=incomplete,
            cancellation_requested=self._shutdown_cancelled,
            task_failures=task_failures,
        )
        self._last_shutdown_report = report
        return report

    async def _run(self, step: LifecycleStep) -> None:
        if step.timeout is None:
            await self._invoke(step.action)
            return
        async with asyncio.timeout(step.timeout):
            await self._invoke(step.action)

    async def _rollback(self, executed: list[LifecycleStep]) -> None:
        for step in reversed(executed):
            if step.rollback is None:
                continue
            try:
                await self._run(LifecycleStep(step.name, step.rollback, timeout=step.timeout))
            except Exception as exc:  # noqa: BLE001 - 回滚失败不得覆盖原始启动错误
                log_event(
                    self._logger,
                    logging.ERROR,
                    "lifecycle_rollback_failed",
                    f"回滚步骤失败: {step.name}",
                    component="lifecycle",
                )
                self._logger.debug("rollback step %s failed: %s", step.name, exc)

    @staticmethod
    async def _invoke(action: StepAction) -> None:
        result = action()
        if inspect.isawaitable(result):
            await result

    def _ensure_registerable(self) -> None:
        if self._state is not LifecycleState.CREATED:
            raise LifecycleStateError(
                "启动后不允许再注册生命周期步骤",
                details={"state": self._state.value},
            )

    def _transition(self, target: LifecycleState) -> None:
        if not can_transition(self._state, target):
            raise LifecycleStateError(
                "生命周期状态迁移非法",
                details={"from": self._state.value, "to": target.value},
            )
        self._state = target

    def _force_state(self, target: LifecycleState) -> None:
        self._state = target

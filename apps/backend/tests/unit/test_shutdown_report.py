"""E13-B03-01：ShutdownReport 结构与聚合语义。

覆盖：全部成功、首/中步失败、多步失败、步骤超时、全局超时导致未完成、
SKIPPED 标记、重复调用返回同一报告、JSON 序列化与敏感信息不泄漏，
以及关闭降级日志标记（E13-B03-02）。
"""

from __future__ import annotations

import asyncio
import json
import logging

from core.errors import StartupError
from core.lifecycle.manager import LifecycleManager
from core.lifecycle.report import (
    ShutdownOverallStatus,
    ShutdownStepStatus,
)
from core.logging import capture_logs


async def _started_manager(
    steps: list[tuple[str, object, float | None]],
    *,
    shutdown_timeout: float = 10.0,
) -> LifecycleManager:
    manager = LifecycleManager(shutdown_timeout=shutdown_timeout)
    for name, action, timeout in steps:
        manager.register_shutdown_step(name, action, timeout=timeout)  # type: ignore[arg-type]
    await manager.startup()
    return manager


async def _noop() -> None:
    return None


async def test_all_steps_succeed() -> None:
    manager = await _started_manager(
        [("auth", _noop, None), ("database", _noop, None), ("logging", _noop, None)]
    )

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.SUCCESS
    assert report.incomplete is False
    assert [step.name for step in report.steps] == ["auth", "database", "logging"]
    assert all(step.status is ShutdownStepStatus.SUCCESS for step in report.steps)
    assert all(step.duration_ms >= 0 for step in report.steps)
    assert report.failed_steps == ()
    assert report.timed_out_steps == ()
    assert report.skipped_steps == ()
    assert report.cancellation_requested is False


async def test_first_step_failure_does_not_block_remaining() -> None:
    executed: list[str] = []

    async def broken() -> None:
        raise RuntimeError("auth cleanup failed")

    async def later() -> None:
        executed.append("database")

    manager = await _started_manager([("auth", broken, None), ("database", later, None)])

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.PARTIAL_FAILURE
    assert [step.status for step in report.steps] == [
        ShutdownStepStatus.FAILED,
        ShutdownStepStatus.SUCCESS,
    ]
    assert executed == ["database"]
    assert report.failed_steps[0].name == "auth"
    assert report.failed_steps[0].error_type == "RuntimeError"
    assert report.failed_steps[0].error_code == "INTERNAL_ERROR"


async def test_middle_step_failure_keeps_later_steps() -> None:
    executed: list[str] = []

    async def ok(name: str):
        async def action() -> None:
            executed.append(name)

        return action

    async def broken() -> None:
        raise RuntimeError("events stop failed")

    manager = await _started_manager(
        [
            ("auth", await ok("auth"), None),
            ("events", broken, None),
            ("database", await ok("database"), None),
        ]
    )

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.PARTIAL_FAILURE
    assert executed == ["auth", "database"]
    assert [step.name for step in report.failed_steps] == ["events"]


async def test_multiple_failures_are_all_recorded() -> None:
    async def broken_auth() -> None:
        raise RuntimeError("auth")

    async def broken_events() -> None:
        raise StartupError("事件派发器停止失败")

    manager = await _started_manager([("auth", broken_auth, None), ("events", broken_events, None)])

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.PARTIAL_FAILURE
    assert len(report.failed_steps) == 2
    codes = {step.name: step.error_code for step in report.failed_steps}
    assert codes == {"auth": "INTERNAL_ERROR", "events": "STARTUP_ERROR"}
    messages = {step.name: step.message for step in report.failed_steps}
    assert messages["events"] == "事件派发器停止失败"


async def test_step_timeout_is_reported_as_timeout() -> None:
    async def slow() -> None:
        await asyncio.sleep(5)

    async def later() -> None:
        return None

    manager = await _started_manager(
        [("events", slow, 0.05), ("database", later, None)], shutdown_timeout=10.0
    )

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.PARTIAL_FAILURE
    assert report.steps[0].status is ShutdownStepStatus.TIMEOUT
    assert report.steps[0].error_code == "STEP_TIMEOUT"
    assert report.steps[1].status is ShutdownStepStatus.SUCCESS
    assert report.timed_out_steps[0].name == "events"
    assert report.incomplete is False


async def test_global_timeout_marks_incomplete_and_skips_remaining() -> None:
    async def slow() -> None:
        await asyncio.sleep(5)

    async def never_runs() -> None:  # pragma: no cover - 断言未执行
        raise AssertionError("全局超时后不应继续执行")

    manager = await _started_manager(
        [("events", slow, None), ("database", never_runs, None), ("logging", never_runs, None)],
        shutdown_timeout=0.05,
    )

    report = await manager.shutdown()

    assert report.overall_status is ShutdownOverallStatus.INCOMPLETE
    assert report.incomplete is True
    assert report.steps[0].status is ShutdownStepStatus.TIMEOUT
    assert report.steps[0].error_code == "SHUTDOWN_TIMEOUT"
    assert [step.name for step in report.skipped_steps] == ["database", "logging"]
    assert all(step.status is ShutdownStepStatus.SKIPPED for step in report.steps[1:])


async def test_repeated_shutdown_returns_same_final_report() -> None:
    manager = await _started_manager([("auth", _noop, None)])

    first = await manager.shutdown()
    second = await manager.shutdown()

    assert first is second
    assert manager.last_shutdown_report is first
    assert second.overall_status is ShutdownOverallStatus.SUCCESS


async def test_report_is_json_serializable() -> None:
    async def broken() -> None:
        raise RuntimeError("boom")

    manager = await _started_manager([("auth", broken, None), ("database", _noop, None)])
    report = await manager.shutdown()

    payload = json.loads(json.dumps(report.to_dict()))

    assert payload["overall_status"] == "PARTIAL_FAILURE"
    assert payload["failed_steps"] == ["auth"]
    assert payload["timed_out_steps"] == []
    assert payload["skipped_steps"] == []
    assert payload["incomplete"] is False
    assert payload["cancellation_requested"] is False
    assert [step["status"] for step in payload["steps"]] == ["FAILED", "SUCCESS"]
    assert isinstance(payload["duration_ms"], int)
    assert payload["started_at"].endswith("+00:00") or payload["started_at"].endswith("Z")


async def test_report_does_not_leak_sensitive_exception_text() -> None:
    async def leaky() -> None:
        raise RuntimeError("password=hunter2 dsn=postgresql://user:secret@db/app")

    manager = await _started_manager([("database", leaky, None)])
    report = await manager.shutdown()

    serialized = json.dumps(report.to_dict())
    assert "hunter2" not in serialized
    assert "secret" not in serialized
    assert "postgresql://" not in serialized
    step = report.failed_steps[0]
    assert step.error_type == "RuntimeError"
    assert step.message == "步骤执行失败（内部错误）"


async def test_degraded_shutdown_emits_shutdown_degraded_log() -> None:
    async def broken() -> None:
        raise RuntimeError("stop failed")

    manager = await _started_manager([("auth", broken, None), ("database", _noop, None)])

    with capture_logs(level=logging.ERROR) as records:
        report = await manager.shutdown()

    assert report.degraded is True
    degraded = [item for item in records if item["event"] == "shutdown_degraded"]
    assert len(degraded) == 1
    entry = degraded[0]
    assert entry["error_code"] == "SHUTDOWN_DEGRADED"
    assert entry["overall_status"] == "PARTIAL_FAILURE"
    assert entry["failed_step_summary"] == "auth(INTERNAL_ERROR)"
    assert "auth(INTERNAL_ERROR)" in entry["message"]


async def test_normal_shutdown_has_no_degraded_marker() -> None:
    manager = await _started_manager([("auth", _noop, None), ("database", _noop, None)])

    with capture_logs() as records:
        report = await manager.shutdown()

    assert report.degraded is False
    assert [item for item in records if item["event"] == "shutdown_degraded"] == []
    assert all("shutdown_degraded" not in item.get("message", "") for item in records)

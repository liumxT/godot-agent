"""E13-B04：关闭与并发热路径（真实 Lifespan + SQLite）。

补齐 B-04 中「恢复扫描与关闭并发」缺口，并覆盖「执行中关闭」的真实路径：

- 恢复扫描执行期间触发 Lifespan 关闭，扫描任务被取消且早于 Database Dispose；
- 受管执行任务持续访问 SQLite 时触发关闭，任务停止后不再产生写入。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from bootstrap.application import create_app
from bootstrap.startup import start_agent_recovery_sweep
from config.settings import load_settings
from core.lifecycle.report import ShutdownStepStatus
from core.tasks import BackgroundTaskManager
from infrastructure.database.service import DatabaseService
from modules.agent_runtime.recovery import RecoveryCoordinator


@asynccontextmanager
async def _running(tmp_path: Path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'b04_hotpath.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


def _step(report: Any, name: str) -> Any:
    return next(item for item in report.steps if item.name == name)


async def _wait_sweep_idle(tasks: BackgroundTaskManager) -> None:
    for _ in range(100):
        if "agent-recovery-sweep" not in tasks.active_task_names:
            return
        await asyncio.sleep(0.01)
    pytest.fail("启动期恢复扫描未在预期时间内结束")


async def test_lifespan_shutdown_cancels_inflight_recovery_sweep(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        services = app.state.services
        tasks = services.get("background_tasks", BackgroundTaskManager)
        database = services.get("database", DatabaseService)
        coordinator = services.get("agent_recovery_coordinator", RecoveryCoordinator)
        await _wait_sweep_idle(tasks)

        entered = asyncio.Event()
        release = asyncio.Event()
        observed: dict[str, bool] = {}
        original = coordinator.recover_all

        async def blocking_recover(*, limit: int = 200):
            entered.set()
            try:
                await release.wait()
            finally:
                # 取消发生时应仍持有数据库，Dispose 不允许早于扫描收敛。
                observed["database_initialized"] = database.is_initialized
            return await original(limit=limit)

        coordinator.recover_all = blocking_recover  # type: ignore[method-assign]
        sweep = start_agent_recovery_sweep(
            task_manager=tasks,
            services=services,
            logger=logging.getLogger("test.b04"),
        )
        assert sweep is not None
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert "agent-recovery-sweep" in tasks.active_task_names
        assert database.is_initialized is True

    report = app.state.shutdown_report
    assert sweep.done() is True
    assert sweep.cancelled() is True
    assert observed["database_initialized"] is True
    assert tasks.closed is True
    assert tasks.active_count == 0
    assert database.is_initialized is False
    assert report.succeeded is True
    assert _step(report, "background_tasks").status is ShutdownStepStatus.SUCCESS
    assert _step(report, "database").status is ShutdownStepStatus.SUCCESS


async def _db_writer(
    database: DatabaseService,
    ticks: list[int],
    failures: list[BaseException],
) -> None:
    while True:
        try:
            async with database.session() as session:
                await session.execute(text("SELECT 1"))
            ticks.append(1)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 - 记录 Dispose 后写入的证据
            failures.append(exc)
            return
        await asyncio.sleep(0.005)


async def test_shutdown_stops_database_writer_before_dispose(tmp_path: Path) -> None:
    async with _running(tmp_path) as app:
        services = app.state.services
        tasks = services.get("background_tasks", BackgroundTaskManager)
        database = services.get("database", DatabaseService)
        ticks: list[int] = []
        failures: list[BaseException] = []

        writer = tasks.create(
            _db_writer(database, ticks, failures), name="chat-agent-loop-ins_hotpath"
        )
        for _ in range(100):
            if ticks:
                break
            await asyncio.sleep(0.01)
        assert ticks, "执行任务未在预期时间内产生数据库写入"

    report = app.state.shutdown_report
    assert writer.cancelled() is True
    assert failures == []
    assert tasks.closed is True
    assert tasks.active_count == 0
    assert database.is_initialized is False
    assert report.succeeded is True
    assert _step(report, "background_tasks").status is ShutdownStepStatus.SUCCESS
    assert _step(report, "database").status is ShutdownStepStatus.SUCCESS

    frozen = len(ticks)
    await asyncio.sleep(0.05)
    assert len(ticks) == frozen

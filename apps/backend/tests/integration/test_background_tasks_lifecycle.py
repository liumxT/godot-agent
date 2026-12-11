"""E13-B01：真实应用生命周期关闭后不得遗留受管后台任务。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from bootstrap.application import create_app
from config.settings import load_settings
from core.tasks import BackgroundTaskManager


@asynccontextmanager
async def _running(tmp_path):
    settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'tasks.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    app = create_app(settings)
    async with app.state.lifecycle.lifespan(app):
        yield app


async def test_lifespan_shutdown_closes_managed_tasks(tmp_path) -> None:
    manager: BackgroundTaskManager | None = None
    async with _running(tmp_path) as app:
        manager = app.state.services.get("background_tasks", BackgroundTaskManager)
        started = asyncio.Event()

        async def wait() -> None:
            started.set()
            await asyncio.sleep(3600)

        manager.create(wait(), name="probe-task")
        await started.wait()
        assert manager.active_count == 1

    assert manager is not None
    assert manager.closed is True
    assert manager.active_count == 0

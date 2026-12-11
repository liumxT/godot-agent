"""安全回归测试共享工具（B-07）。

所有安全用例共用同一套临时数据库与真实 lifespan，避免测试替身掩盖启动路径。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from bootstrap.application import create_app
from config.settings import Settings, load_settings


def security_settings(tmp_path: Path, **overrides: Any) -> Settings:
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'security.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
        **overrides,
    )


@asynccontextmanager
async def running_app(
    tmp_path: Path, **overrides: Any
) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    app = create_app(security_settings(tmp_path, **overrides))
    async with app.state.lifecycle.lifespan(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield app, client

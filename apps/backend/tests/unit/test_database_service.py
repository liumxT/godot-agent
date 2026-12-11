"""数据库服务测试（E1-T03-UT-001…004 / IT-003）。"""

from __future__ import annotations

import asyncio
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from config.settings import Settings, load_settings
from core.errors import DatabaseError, StartupError
from infrastructure.database.errors import translate_db_error
from infrastructure.database.health import check as check_health
from infrastructure.database.service import DatabaseService


def _settings(tmp_path: Path, *, directory: str = "data") -> Settings:
    database = tmp_path / directory / "service.db"
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        environment="test",
    )


@pytest.fixture()
async def service(tmp_path: Path) -> AsyncIterator[DatabaseService]:
    database = DatabaseService(_settings(tmp_path))
    await database.initialize()
    yield database
    await database.dispose()


async def test_initialize_creates_database(service: DatabaseService, tmp_path: Path) -> None:
    assert service.is_initialized is True
    assert (tmp_path / "data" / "service.db").exists()
    async with service.session() as session:
        await session.execute(text("SELECT 1"))


async def test_wal_and_foreign_keys(service: DatabaseService) -> None:
    async with service.engine.connect() as connection:
        journal_mode = (await connection.exec_driver_sql("PRAGMA journal_mode")).scalar()
        foreign_keys = (await connection.exec_driver_sql("PRAGMA foreign_keys")).scalar()

    assert str(journal_mode).lower() == "wal"
    assert foreign_keys == 1


async def test_dispose_is_idempotent(service: DatabaseService) -> None:
    await service.dispose()
    await service.dispose()

    assert service.is_initialized is False
    assert await service.ping() is False


async def test_health_reports_integrity(service: DatabaseService) -> None:
    health = await check_health(service)

    assert health.available is True
    assert health.integrity == "ok"
    assert health.error is None


async def test_blocked_parent_directory_raises_startup_error(tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    database = DatabaseService(
        load_settings(
            _env_file=None,
            database_url=f"sqlite+aiosqlite:///{blocker.as_posix()}/service.db",
            environment="test",
        )
    )

    with pytest.raises(StartupError):
        await database.initialize()


async def test_readonly_database_is_rejected(tmp_path: Path) -> None:
    database = DatabaseService(_settings(tmp_path))
    await database.initialize()
    await database.dispose()
    path = tmp_path / "data" / "service.db"
    path.chmod(stat.S_IREAD)
    try:
        readonly = DatabaseService(_settings(tmp_path))
        with pytest.raises(StartupError) as error:
            await readonly.initialize()
        assert "不可写" in str(error.value)
    finally:
        path.chmod(stat.S_IWRITE)


async def test_corrupted_database_is_rejected(tmp_path: Path) -> None:
    database = DatabaseService(_settings(tmp_path))
    await database.initialize()
    async with database.engine.begin() as connection:
        await connection.exec_driver_sql("CREATE TABLE t (id INTEGER PRIMARY KEY, value TEXT)")
        for index in range(200):
            await connection.exec_driver_sql(
                "INSERT INTO t (value) VALUES (?)", (f"row-{index}-{'x' * 60}",)
            )
    await database.dispose()

    path = tmp_path / "data" / "service.db"
    raw = path.read_bytes()
    assert len(raw) > 8192
    path.write_bytes(raw[:4096] + b"\x00" * 4096 + raw[8192:])

    with pytest.raises((StartupError, DatabaseError)):
        await DatabaseService(_settings(tmp_path)).initialize()


def test_operational_error_maps_to_unavailable() -> None:
    error = translate_db_error(OperationalError("SELECT 1", {}, Exception("disk I/O error")))

    assert error.code == "DATABASE_UNAVAILABLE"
    assert error.retryable is True


def test_integrity_error_maps_to_integrity_code() -> None:
    error = translate_db_error(IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed")))

    assert error.code == "DATABASE_INTEGRITY_ERROR"
    assert error.retryable is False


class _StubEngine:
    """可控的 ``engine.dispose()`` 替身：记录调用次数、并发度与失败次数。"""

    def __init__(self) -> None:
        self.dispose_calls = 0
        self.active = 0
        self.max_active = 0
        self.fail_times = 0
        self.failure: BaseException = RuntimeError("dispose failed")
        self.gate = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def dispose(self) -> None:
        self.dispose_calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.started.set()
        try:
            if self.gate:
                await self.release.wait()
            if self.fail_times > 0:
                self.fail_times -= 1
                raise self.failure
        finally:
            self.active -= 1


def _service_with_stub(engine: _StubEngine) -> DatabaseService:
    """构造只持有替身引擎的服务实例，不接触真实数据库。"""

    database = DatabaseService(
        load_settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            environment="test",
        )
    )
    database._engine = cast(Any, engine)
    database._session_factory = cast(Any, object())
    return database


async def test_dispose_commits_disposed_state_only_after_success() -> None:
    engine = _StubEngine()
    service = _service_with_stub(engine)

    assert service._disposed is False
    assert service._disposing is False

    await service.dispose()

    assert engine.dispose_calls == 1
    assert service._disposed is True
    assert service._disposing is False
    assert service._engine is None
    assert service._session_factory is None
    assert service.is_initialized is False


async def test_disposing_state_is_visible_while_release_in_progress() -> None:
    engine = _StubEngine()
    engine.gate = True
    service = _service_with_stub(engine)

    task = asyncio.create_task(service.dispose())
    await engine.started.wait()

    assert service._disposing is True
    assert service._disposed is False

    engine.release.set()
    await task

    assert service._disposing is False
    assert service._disposed is True


async def test_dispose_exception_keeps_retryable_state() -> None:
    engine = _StubEngine()
    engine.fail_times = 1
    service = _service_with_stub(engine)

    with pytest.raises(RuntimeError):
        await service.dispose()

    assert service._disposed is False
    assert service._disposing is False
    assert service._engine is engine
    assert service._session_factory is not None
    assert service.is_initialized is True


async def test_dispose_succeeds_after_exception() -> None:
    engine = _StubEngine()
    engine.fail_times = 1
    service = _service_with_stub(engine)

    with pytest.raises(RuntimeError):
        await service.dispose()

    await service.dispose()

    assert engine.dispose_calls == 2
    assert service._disposed is True
    assert service._engine is None


async def test_dispose_cancellation_is_not_swallowed_and_state_is_retryable() -> None:
    engine = _StubEngine()
    engine.failure = asyncio.CancelledError()
    engine.fail_times = 1
    service = _service_with_stub(engine)

    with pytest.raises(asyncio.CancelledError):
        await service.dispose()

    assert service._disposed is False
    assert service._disposing is False
    assert service._engine is engine

    await service.dispose()

    assert engine.dispose_calls == 2
    assert service._disposed is True


async def test_dispose_success_is_idempotent() -> None:
    engine = _StubEngine()
    service = _service_with_stub(engine)

    await service.dispose()
    await service.dispose()
    await service.dispose()

    assert engine.dispose_calls == 1
    assert service._disposed is True


async def test_concurrent_dispose_runs_engine_release_once() -> None:
    engine = _StubEngine()
    engine.gate = True
    service = _service_with_stub(engine)

    first = asyncio.create_task(service.dispose())
    await engine.started.wait()
    second = asyncio.create_task(service.dispose())
    await asyncio.sleep(0)

    assert second.done() is False

    engine.release.set()
    await asyncio.gather(first, second)

    assert engine.dispose_calls == 1
    assert engine.max_active == 1
    assert service._disposed is True


async def test_concurrent_dispose_does_not_fake_success_when_release_fails() -> None:
    engine = _StubEngine()
    engine.gate = True
    engine.fail_times = 2
    service = _service_with_stub(engine)

    first = asyncio.create_task(service.dispose())
    await engine.started.wait()
    second = asyncio.create_task(service.dispose())
    await asyncio.sleep(0)
    engine.release.set()

    results = await asyncio.gather(first, second, return_exceptions=True)

    assert all(isinstance(result, RuntimeError) for result in results)
    assert engine.dispose_calls == 2
    assert engine.max_active == 1
    assert service._disposed is False
    assert service._engine is engine

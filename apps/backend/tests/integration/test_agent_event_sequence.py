"""B-04：Agent 事件序号并发热路径回归（唯一约束竞态）。

``agent_events.sequence_number`` 在同一 Instance 内唯一：并发 ``append`` 必须
串行分配序号并全部落库；当其它写入方（独立 Service 实例，等价于另一个进程）
先占用序号时，必须自动重试收敛，而不是把 DATABASE_INTEGRITY_ERROR 抛给调用方。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from config.settings import Settings, load_settings
from infrastructure.database.manager import MigrationService
from infrastructure.database.service import DatabaseService
from modules.agent_runtime.events import AgentEventService


@pytest.fixture()
async def database(tmp_path: Path) -> AsyncIterator[DatabaseService]:
    settings: Settings = load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'events.db').as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )
    database = DatabaseService(settings)
    await database.initialize()
    await MigrationService(settings, database=database).run()
    await _seed_instance(database)
    yield database
    await database.dispose()


async def _seed_instance(database: DatabaseService) -> None:
    """插入本用例所需的 Instance；外键链与序号逻辑无关，仅在该连接关闭外键校验。"""

    async with database.session() as session:
        await session.execute(text("PRAGMA foreign_keys=OFF"))
        await session.execute(
            text(
                "INSERT INTO agent_instances (instance_id, agent_definition_id, agent_version,"
                " project_id, config_snapshot_id, status, version, created_at, updated_at)"
                " VALUES ('ins_seq', 'def_seq', '1.0.0', 'proj_seq', 'snap_seq', 'RUNNING', 1,"
                " :now, :now)"
            ),
            {"now": datetime.now(UTC).isoformat()},
        )
        await session.execute(text("PRAGMA foreign_keys=ON"))
        await session.commit()


async def test_concurrent_append_allocates_unique_sequences(
    database: DatabaseService,
) -> None:
    service = AgentEventService(database)

    views = await asyncio.gather(
        *(service.append("ins_seq", "PLAN_UPDATED", payload={"i": index}) for index in range(8))
    )

    assert sorted(view.sequence_number for view in views) == list(range(1, 9))
    persisted = await service.list_after("ins_seq", limit=200)
    assert [item.sequence_number for item in persisted] == list(range(1, 9))


async def test_append_retries_when_other_writer_takes_sequence(
    database: DatabaseService,
) -> None:
    """独立 Service 实例不共享进程内锁，等价于跨进程写入方：必须重试收敛。"""

    first = AgentEventService(database)
    second = AgentEventService(database)

    views = await asyncio.gather(
        *(
            first.append("ins_seq", "PLAN_UPDATED", payload={"writer": "a", "i": index})
            for index in range(4)
        ),
        *(
            second.append("ins_seq", "PLAN_UPDATED", payload={"writer": "b", "i": index})
            for index in range(4)
        ),
    )

    assert sorted(view.sequence_number for view in views) == list(range(1, 9))
    assert await first.last_sequence("ins_seq") == 8

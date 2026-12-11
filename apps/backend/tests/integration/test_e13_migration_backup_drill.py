"""E13-B14 迁移失败与备份恢复演练。

覆盖：升级失败自动备份、降级启动阻断（不产生备份）、从升级前备份恢复后可启动。
"""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bootstrap.application import create_app
from config.settings import Settings, load_settings
from core.errors import MigrationError
from infrastructure.database import manager as migration_module
from infrastructure.database.manager import BACKEND_ROOT, MigrationService
from infrastructure.database.service import DatabaseService

HEAD = "000035"

_FAILED_MIGRATION = '''"""drill: 模拟升级脚本执行失败。"""

from alembic import op  # noqa: F401

revision = "000036"
down_revision = "000035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    raise RuntimeError("drill upgrade failure")


def downgrade() -> None:
    pass
'''


def _settings(tmp_path: Path) -> Settings:
    database = tmp_path / "data" / "drill.db"
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        environment="test",
        data_dir=str(tmp_path),
    )


def _db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "drill.db"


@pytest.fixture()
async def service(tmp_path: Path) -> AsyncIterator[MigrationService]:
    database = DatabaseService(_settings(tmp_path))
    await database.initialize()
    yield MigrationService(_settings(tmp_path), database=database)
    await database.dispose()


def _backup_files(tmp_path: Path) -> list[Path]:
    directory = tmp_path / "data" / "backups"
    return sorted(directory.glob("*.db")) if directory.exists() else []


def _write_marker(db_path: Path, value: str) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS drill_marker (value TEXT NOT NULL)")
        connection.execute("INSERT INTO drill_marker VALUES (?)", (value,))
        connection.commit()


def _read_markers(db_path: Path) -> list[str]:
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute("SELECT value FROM drill_marker ORDER BY rowid").fetchall()
    return [row[0] for row in rows]


def _set_version(db_path: Path, revision: str) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE alembic_version SET version_num = ?", (revision,))
        connection.commit()


def _simulate_pending_upgrade(db_path: Path) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("DELETE FROM alembic_version")
        connection.commit()


async def test_upgrade_failure_creates_backup_and_marks_failure(
    service: MigrationService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await service.run()
    db_path = _db_path(tmp_path)
    _write_marker(db_path, "before-upgrade")
    backups_before = len(_backup_files(tmp_path))

    _simulate_pending_upgrade(db_path)

    def _boom(_config, _revision: str) -> None:
        raise RuntimeError("drill upgrade failure")

    monkeypatch.setattr(migration_module.command, "upgrade", _boom)

    with pytest.raises(MigrationError) as exc_info:
        await service.run()

    details = exc_info.value.details
    assert details["from_revision"] == ""
    backup = Path(details["backup"])
    assert backup.exists()
    assert backup.stat().st_size > 0
    assert len(_backup_files(tmp_path)) == backups_before + 1

    with sqlite3.connect(db_path) as connection:
        last = connection.execute(
            "SELECT revision, status FROM migration_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert last == (HEAD, "failed")


async def test_downgrade_is_blocked_before_backup(
    service: MigrationService, tmp_path: Path
) -> None:
    await service.run()
    db_path = _db_path(tmp_path)
    backups_before = len(_backup_files(tmp_path))

    _set_version(db_path, "999999")

    with pytest.raises(MigrationError) as exc_info:
        await service.run()

    error = exc_info.value
    assert error.code == "SCHEMA_DOWNGRADE_BLOCKED"
    assert error.details["current"] == "999999"
    assert error.details["head"] == HEAD
    assert len(_backup_files(tmp_path)) == backups_before

    with pytest.raises(MigrationError):
        await service.verify_at_head()


async def test_restore_backup_then_app_starts(
    service: MigrationService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await service.run()
    db_path = _db_path(tmp_path)
    _write_marker(db_path, "keep-me")

    # 模拟“新版包含一个会失败的迁移脚本”：head 前移到 000036，升级在 000036 失败。
    drill_root = tmp_path / "drill_backend"
    drill_root.mkdir()
    shutil.copytree(BACKEND_ROOT / "migrations", drill_root / "migrations")
    shutil.copyfile(BACKEND_ROOT / "alembic.ini", drill_root / "alembic.ini")
    (drill_root / "migrations" / "versions" / "000036_drill_failure.py").write_text(
        _FAILED_MIGRATION, encoding="utf-8"
    )
    monkeypatch.setattr(migration_module, "BACKEND_ROOT", drill_root)

    with pytest.raises(MigrationError) as exc_info:
        await service.run()
    backup = Path(exc_info.value.details["backup"])
    assert backup.exists()
    assert await service.current_revision() == HEAD

    # 回滚到升级前版本 + 恢复升级前备份（模拟运维处置）。
    monkeypatch.undo()
    await service.database.dispose()
    with sqlite3.connect(backup) as source, sqlite3.connect(db_path) as target:
        source.backup(target)
    assert _read_markers(db_path) == ["keep-me"]

    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200

    with sqlite3.connect(db_path) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        last = connection.execute(
            "SELECT revision, status FROM migration_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert version == (HEAD,)
    assert last == (HEAD, "applied")
    assert _read_markers(db_path) == ["keep-me"]

#!/usr/bin/env python3
"""E13-B14：迁移失败与备份恢复演练。

演练序列（全部在临时数据目录内执行，不触碰真实数据）：

1. 正常升级到 head 并写入演练标记数据；
2. 追加一个必然失败的迁移脚本 → 升级失败：断言已自动备份、历史记录为 failed；
3. 把库版本改为当前脚本链之外的版本 → 降级启动：断言被显式阻断且不产生新备份；
4. 用升级前备份覆盖主库 → 重新启动应用：断言健康检查通过、版本回到 head、标记数据仍在。

用法（在 Backend 虚拟环境中运行）::

    cd apps/backend
    .\\.venv\\Scripts\\python.exe ..\\..\\scripts\\testing\\migration_backup_drill.py

结果写入 ``artifacts/e13-b14/migration-backup-drill.json``；退出码 0 = PASS，1 = FAIL。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "apps" / "backend"
OUTPUT = ROOT / "artifacts" / "e13-b14" / "migration-backup-drill.json"
WORK = ROOT / "artifacts" / "e13-b14" / "work"
sys.path.insert(0, str(BACKEND / "src"))

from fastapi.testclient import TestClient

from bootstrap.application import create_app
from config.settings import Settings, load_settings
from core.errors import MigrationError
from infrastructure.database import manager as migration_module
from infrastructure.database.manager import MigrationService
from infrastructure.database.service import DatabaseService

FAILED_MIGRATION = '''"""drill: 演练用失败迁移。"""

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


def _settings(work: Path) -> Settings:
    database = work / "data" / "drill.db"
    return load_settings(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{database.as_posix()}",
        environment="test",
        data_dir=str(work),
    )


def _db_path(work: Path) -> Path:
    return work / "data" / "drill.db"


def _backups(work: Path) -> list[Path]:
    directory = work / "data" / "backups"
    return sorted(directory.glob("*.db")) if directory.exists() else []


def _write_marker(db_path: Path, value: str) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS drill_marker (value TEXT NOT NULL)")
        connection.execute("INSERT INTO drill_marker VALUES (?)", (value,))
        connection.commit()


def _markers(db_path: Path) -> list[str]:
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute("SELECT value FROM drill_marker ORDER BY rowid").fetchall()
    return [row[0] for row in rows]


def _last_history(db_path: Path) -> tuple[str, str]:
    with sqlite3.connect(db_path) as connection:
        row = connection.execute(
            "SELECT revision, status FROM migration_history ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return (str(row[0]), str(row[1]))


def _set_version(db_path: Path, revision: str) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE alembic_version SET version_num = ?", (revision,))
        connection.commit()


def _prepare_failed_upgrade(work: Path) -> Path:
    drill_root = work / "drill_backend"
    if drill_root.exists():
        shutil.rmtree(drill_root)
    drill_root.mkdir(parents=True)
    shutil.copytree(migration_module.BACKEND_ROOT / "migrations", drill_root / "migrations")
    shutil.copyfile(migration_module.BACKEND_ROOT / "alembic.ini", drill_root / "alembic.ini")
    (drill_root / "migrations" / "versions" / "000036_drill_failure.py").write_text(
        FAILED_MIGRATION, encoding="utf-8"
    )
    return drill_root


async def _run_database_drill(work: Path) -> dict[str, object]:
    settings = _settings(work)
    database = DatabaseService(settings)
    await database.initialize()
    service = MigrationService(settings, database=database)
    checks: dict[str, bool] = {}
    evidence: dict[str, object] = {}
    try:
        baseline = await service.run()
        head = service.head_revision() or ""
        checks["baseline_at_head"] = baseline.to_revision == head
        db_path = _db_path(work)
        _write_marker(db_path, "drill-marker")
        evidence["head_revision"] = head
        backups_before = len(_backups(work))

        original_root = migration_module.BACKEND_ROOT
        drill_root = _prepare_failed_upgrade(work)
        migration_module.BACKEND_ROOT = drill_root
        try:
            try:
                await service.run()
            except MigrationError as exc:
                backup = Path(str(exc.details.get("backup", "")))
                evidence["upgrade_failure"] = {
                    "error_code": exc.code,
                    "backup": str(backup),
                    "backup_exists": backup.exists(),
                }
                checks["failed_upgrade_auto_backup"] = backup.exists() and backup.stat().st_size > 0
                # 失败记录归属“本次要升级到的 head”，即演练脚本 000036。
                checks["failed_upgrade_recorded"] = _last_history(db_path) == ("000036", "failed")
            else:
                checks["failed_upgrade_auto_backup"] = False
                checks["failed_upgrade_recorded"] = False
                backup = Path()
        finally:
            migration_module.BACKEND_ROOT = original_root

        backups_after_failure = len(_backups(work))
        checks["failure_backup_count"] = backups_after_failure == backups_before + 1

        _set_version(db_path, "999999")
        try:
            await service.run()
        except MigrationError as exc:
            evidence["downgrade"] = {"error_code": exc.code, "details": exc.details}
            checks["downgrade_blocked"] = exc.code == "SCHEMA_DOWNGRADE_BLOCKED"
        else:
            checks["downgrade_blocked"] = False
        checks["downgrade_no_backup"] = len(_backups(work)) == backups_after_failure

        await database.dispose()
        with sqlite3.connect(backup) as source, sqlite3.connect(db_path) as target:
            source.backup(target)
        checks["restore_keeps_data"] = _markers(db_path) == ["drill-marker"]
    finally:
        await database.dispose()

    app = create_app(_settings(work))
    with TestClient(app) as client:
        health = client.get("/health")
        evidence["startup_status"] = health.status_code
        checks["startup_healthy"] = health.status_code == 200

    db_path = _db_path(work)
    with sqlite3.connect(db_path) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
    evidence["restored_version"] = version[0] if version else None
    evidence["restored_history"] = _last_history(db_path)
    checks["restored_at_head"] = (version[0] if version else None) == head
    checks["restored_history_applied"] = _last_history(db_path) == (head, "applied")
    checks["marker_after_restart"] = _markers(db_path) == ["drill-marker"]
    return {"checks": checks, "evidence": evidence}


def main() -> int:
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)

    import asyncio

    result = asyncio.run(_run_database_drill(WORK))
    checks: dict[str, bool] = result["checks"]  # type: ignore[assignment]
    passed = all(checks.values())
    payload = {
        "drill": "E13-B14 migration failure & backup restore",
        "generated_at": datetime.now(UTC).isoformat(),
        "status": "PASS" if passed else "FAIL",
        "checks": checks,
        "evidence": result["evidence"],
    }
    OUTPUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

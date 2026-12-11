# E13-B14 迁移失败与备份恢复演练

> 日期：2026-12-11  
> 关联风险：数据库升级失败/降级/恢复路径不可验证  
> 依据：[E13-backlog.md](E13-backlog.md) Phase 3 · B-14  
> 验收：演练脚本与报告归档；升级失败自动备份；降级阻断；恢复后可启动。

## 1. 结论

既有能力已覆盖大部分要求：`MigrationService.run` 先备份再升级、失败写 `migration_history.failed` 并在错误详情携带备份路径；`ProductMigrationService.plan` 在产品层返回 `DOWNGRADE_BLOCKED`；`BackupService` / `RecoveryService` 提供备份校验与恢复。

审计发现 1 处真实缺口并修复：

| # | 缺口 | 影响 | 修复 |
| --- | --- | --- | --- |
| G1 | 启动时的“库版本高于当前脚本链”（产品降级）没有显式阻断 | 依赖 alembic 报 `Can't locate revision`，被归类为普通升级失败；且在失败前先做一次无意义备份，容易误导运维 | `MigrationService.run` 在备份/升级前校验当前 revision 是否属于当前脚本链，不属于则抛 `SCHEMA_DOWNGRADE_BLOCKED`，不创建备份 |

## 2. 修改文件

| 文件 | 变更 |
| --- | --- |
| `apps/backend/src/infrastructure/database/manager.py` | 新增 `_reject_unknown_revision`，在备份前阻断降级启动 |
| `apps/backend/tests/integration/test_e13_migration_backup_drill.py` | 新增 3 个演练用例（升级失败自动备份 / 降级阻断 / 恢复后可启动） |
| `scripts/testing/migration_backup_drill.py` | 可重复执行的演练脚本，输出 JSON 证据 |

未做数据库结构变更，无 Migration。

## 3. 演练设计

演练全部在临时数据目录内执行（`artifacts/e13-b14/work`），不触碰真实数据：

1. **基线**：正常升级到 head（`000035`），写入演练标记数据 `drill_marker`。
2. **升级失败**：把 `migrations` + `alembic.ini` 复制到临时目录并追加必然失败的 `000036` 迁移，令 head 前移到 `000036` 后执行升级：
   - 断言升级前已自动生成备份且文件非空；
   - 断言 `migration_history` 最后一条为 `000036 / failed`；
   - 断言备份数量恰好 +1。
3. **降级阻断**：把 `alembic_version` 改为脚本链外的 `999999` 后启动迁移：
   - 断言错误码为 `SCHEMA_DOWNGRADE_BLOCKED`，详情包含 `current=999999`、`head=000035`；
   - 断言没有新增备份。
4. **恢复可启动**：回滚到升级前版本（移除失败脚本），用 SQLite 在线备份 API 以升级前备份覆盖主库：
   - 断言版本回到 `000035`、历史最后一条为 `applied`；
   - 断言标记数据仍在；
   - 断言 `create_app` + 启动（真实 lifespan）成功且 `GET /health` 返回 200。

## 4. 演练结果

命令（cwd = `apps/backend`）：

```
.venv\Scripts\python.exe ..\..\scripts\testing\migration_backup_drill.py
→ status: PASS（退出码 0）
```

11 项检查全部通过：

| 检查 | 结果 |
| --- | --- |
| baseline_at_head | PASS |
| failed_upgrade_auto_backup | PASS |
| failed_upgrade_recorded | PASS |
| failure_backup_count | PASS |
| downgrade_blocked | PASS |
| downgrade_no_backup | PASS |
| restore_keeps_data | PASS |
| startup_healthy（/health 200） | PASS |
| restored_at_head | PASS |
| restored_history_applied | PASS |
| marker_after_restart | PASS |

证据文件：[migration-backup-drill.json](file:///D:/godot%20插件agent/artifacts/e13-b14/migration-backup-drill.json)

## 5. 测试证据

修复前（临时禁用降级检查）：

```
pytest tests/integration/test_e13_migration_backup_drill.py::test_downgrade_is_blocked_before_backup -q
→ failed: assert 'MIGRATION_FAILED' == 'SCHEMA_DOWNGRADE_BLOCKED'
  （且失败前已生成备份，证明降级未被前置阻断）
```

修复后：

```
pytest tests/integration/test_migration_service.py tests/integration/test_backup_restore.py \
  tests/integration/test_e13_migration_backup_drill.py -q
→ 14 passed

pytest tests/unit -q
→ 676 passed（与既有基线一致）

ruff check src tests ../../scripts/testing/migration_backup_drill.py
→ All checks passed
ruff format --check src tests ../../scripts/testing/migration_backup_drill.py
→ 528 files already formatted
```

## 6. 验收对照

| 验收标准 | 结果 | 证据 |
| --- | --- | --- |
| 升级失败自动备份 | ✅ | 失败前生成非空备份，备份数 +1；错误详情带备份路径 |
| 降级阻断 | ✅ | `SCHEMA_DOWNGRADE_BLOCKED`，且不创建备份 |
| 恢复后可启动 | ✅ | 备份恢复后版本/历史一致、数据保留、应用启动与健康检查通过 |
| 演练脚本与报告归档 | ✅ | `scripts/testing/migration_backup_drill.py` + 本文 + JSON 证据 |

## 7. 剩余风险

| ID | 风险 | 处理建议 |
| --- | --- | --- |
| R1 | 迁移为 forward-only，失败后只能回到升级前备份，升级期间的数据写入会丢失 | 迁移前置条件已要求“停止写入并备份”，需在发布流程中强制执行 |
| R2 | 备份文件无自动保留/清理策略，长期运行可能累积 | 与 B-05 R5（outbox 无保留清理）一并评估，单独立项 |
| R3 | 恢复动作需停机并以备份覆盖主库，脚本未做“恢复前再备份” | 运维手册要求恢复前先复制当前库；后续可在 `RecoveryService` 中固化为保护副本 |
| R4 | `ProductMigrationService` 失败后进入 `RECOVERY_REQUIRED`，无自动回滚入口 | 保持人工处置（符合“失败不自动重试”约束），需在运维文档中注明 |

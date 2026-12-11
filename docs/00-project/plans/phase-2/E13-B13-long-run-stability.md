# E13-B13：长稳观测报告

> 日期：2026-12-11  
> 关联 Backlog：[B-13 长稳与可靠性矩阵](E13-backlog.md)  
> 观测脚本：[long_run_stability.py](../../../../scripts/testing/long_run_stability.py)  
> 原始数据：`artifacts/long-run-stability.json`（5 分钟）、`artifacts/long-run-stability-extended.json`（30 分钟）、`artifacts/long-run-stability-baseline.json`（10 分钟无负载对照）  
> 可靠性矩阵：[E13-B13-reliability-matrix.md](E13-B13-reliability-matrix.md)

## 1. 目标与验收

按 Backlog B-13：

- 24h 运行、内存 / 句柄 / 事件积压观测；
- 汇总各模块可靠性结论；
- 验收：输出 Reliability Matrix 与长稳报告。

本报告提供**缩短时长**的实际观测数据与结论；24h 运行尚未执行，第 7 节明确列出该限制，不以短窗口结果冒充 24h。

## 2. 现状核查与观测点

| 观测对象 | 取数方式 | 备注 |
| --- | --- | --- |
| 内存 | Windows `GetProcessMemoryInfo`（工作集）/ Linux `/proc/self/status` | 不引入 `psutil`，避免新增依赖 |
| 句柄数 | Windows `GetProcessHandleCount` / Linux `/proc/self/fd` | Windows 下另采线程数 |
| 后台任务 | `BackgroundTaskManager.active_count` / `failures`、`unmanaged_task_names()` | 覆盖受管与裸任务 |
| 健康状态 | `app.health.collect_health()` | 含数据库完整性、迁移头、事件派发、关闭降级 |
| 事件积压 | `OutboxRepository.counts()` / `InboxRepository.counts()` | pending / publishing / failed / published |
| DB 体积 | `sqlite_database_path()` 推导 `.db` / `-wal` / `-shm` | 直接 `stat()` |
| Bridge 指标 | `BridgeMetrics.snapshot()` | 本轮无连接负载 |

仓库内没有现成的长稳脚本；`perf_e1.py` 为一次性性能基线，`stress_sqlite_concurrency.py` 为并发压测，均不覆盖持续运行下的内存 / 句柄 / 积压趋势，因此新增本脚本。

## 3. 方法

### 3.1 运行方式

- 使用真实装配：`create_app(settings)` + `app.state.lifecycle.lifespan(app)`，与生产启动路径一致；
- 使用临时文件库（`artifacts/long-run-work/long-run.db`）与 `environment="test"`，避免污染用户数据；
- 注册探测事件类型 `stability.probe`，通过 `BackgroundTaskManager` 托管写入任务，每 N 秒在 `session + transaction()` 内写 Outbox；
- Outbox 由真实 `EventDispatcher` 消费并写入 Inbox，形成 `Outbox → Dispatcher → Inbox` 持续链路；
- 主循环按固定间隔采样，运行结束设置停止事件、优雅关闭并读取 `ShutdownReport`。

### 3.2 判定口径

- 跳过前 10% 样本作为启动预热，剩余样本对半分为「起始窗口 / 结束窗口」，比较中位数；
- 内存：增长超过 `max(32 MiB, 起始中位数 25%)` 记 WARN；
- 句柄：增长超过 50 记 WARN；
- asyncio 任务：增长超过 10 记 WARN；
- Outbox 积压峰值超过 100 记 WARN；
- 健康检查出现 UNHEALTHY、后台任务失败、探测写入失败、关闭降级、事件 `published` 未增长：记 FAIL；
- 样本数少于 4 记 WARN（趋势不可靠）。

阈值是**趋势告警**而非硬性 SLO；短窗口下的内存增长需要结合 24h 结果解读。

## 4. 环境

| 项 | 值 |
| --- | --- |
| OS | Windows 10 (10.0.19045) |
| CPU | 12 逻辑核（AMD64） |
| Python | 3.14.2 |
| SQLite | 3.50.4 |
| SQLAlchemy / aiosqlite | 2.1.9 / 0.22.1 |
| 运行模式 | 单进程、真实 FastAPI lifespan、临时 SQLite 文件库 |

## 5. 结果

### 5.1 5 分钟观测

参数：`--duration-seconds 300 --sample-interval 10 --workload-interval 2`，共 30 个样本、写入 300 条探测事件。

| 指标 | 起始窗口中位数 | 结束窗口中位数 | 变化 | 判定 |
| --- | --- | --- | --- | --- |
| 工作集内存 | 188.21 MB | 198.68 MB | +10.46 MB（阈值 47.05 MB） | PASS |
| 句柄数 | 220 | 212 | -8（阈值 50） | PASS |
| asyncio 任务数 | 4 | 4 | 0（阈值 10） | PASS |
| Outbox 积压峰值 | — | — | 0（pending 0 / failed 0） | PASS |
| 事件投递 | — | — | 写入 300，`published` +290 | PASS |
| 健康检查 | — | — | 30/30 HEALTHY | PASS |
| 后台任务失败 | — | — | 0 | PASS |
| 关闭报告 | — | — | `SUCCESS`，5 步全部成功，77 ms | PASS |
| 关闭后受管任务 | — | — | active 0 / 裸任务 0 | PASS |

关闭步骤明细：`auth`、`events`、`background_tasks`、`database`、`flush_logging` 全部 `SUCCESS`；`failed_task_count=0`、`timed_out_task_count=0`。

### 5.2 30 分钟延长观测

参数：`--duration-seconds 1800 --sample-interval 30 --workload-interval 5`，共 60 个样本、写入 720 条探测事件。

| 指标 | 结果 | 判定 |
| --- | --- | --- |
| 时长 / 样本 | 1800.0 s / 60 个 | — |
| 工作集内存（稳定窗口） | 195.16 MB → 211.96 MB，+16.80 MB（阈值 48.79 MB） | 脚本 PASS；趋势待 24h 判定 |
| 句柄数（稳定窗口） | 211 → 211，0（阈值 50） | PASS |
| asyncio 任务数（稳定窗口） | 4 → 4，0（阈值 10） | PASS |
| Outbox 积压峰值 | 2（pending 2 / failed 0） | PASS |
| 事件投递 | 写入 720 条，`published` +708 | PASS |
| 健康检查 | 60/60 HEALTHY | PASS |
| 后台任务失败 | 0 | PASS |
| 关闭报告 | `SUCCESS`，82 ms，`failed_task_count=0`、`incomplete=false` | PASS |
| 关闭后受管任务 | active 0 / 裸任务 0 | PASS |
| 脚本判定 | PASS | — |

全窗口内存从 177.85 MB 升至 220.91 MB（+43.06 MB）。句柄与任务数在预热后完全收敛，内存则在 30 分钟内持续单调上升，未见平台期；该趋势不能仅凭脚本阈值判为“稳定”，见第 6、7 节。

### 5.3 对照：10 分钟无持续负载（`artifacts/long-run-stability-baseline.json`）

参数：`--duration-seconds 600 --sample-interval 30 --workload-interval 3600`，仅在启动时写入 2 条探测事件，之后不再持续写入。

| 指标 | 结果 |
| --- | --- |
| 时长 / 样本 | 600 s / 20 个 |
| 工作集内存 | 全窗口 177.60 → 198.76 MB（+21.16 MB）；稳定窗口 188.75 → 194.57 MB（+5.82 MB） |
| 句柄数 / 线程数 | 稳定窗口 212 → 211；线程数预热后恒定 5 |
| asyncio 任务数 | 4 → 4 |
| 健康检查 | 20/20 HEALTHY |
| 关闭报告 | `SUCCESS` |

对照说明：无持续事件写入时内存同样单调增长且未收敛，说明该现象**并非仅由事件写入导致**，更可能来自 Python 分配器 / Windows 工作集在更长预热期内的扩张；但两个窗口都不足以证明会收敛，仍需 24h 观测（R-B13-2）。

### 5.4 相关回归

```powershell
pytest tests/integration/test_background_tasks_lifecycle.py ^
       tests/integration/test_shutdown_hot_path_concurrency.py ^
       tests/integration/test_e13_instance_mutex.py ^
       tests/unit/test_background_tasks.py ^
       tests/unit/test_shutdown_report.py ^
       tests/unit/test_health_service.py -q
```

结果：42 passed（58.18 s）；`ruff check src tests` 与 `ruff format --check src tests` 全部通过。本轮未改动生产代码。

## 6. 分析

1. **生命周期与后台任务**：真实 lifespan 下启动、运行、关闭全链路无失败；5 分钟与 30 分钟运行关闭后受管任务与裸任务均为 0，与 B-01 / B-03 / B-04 的测试结论一致。
2. **事件链路**：写入的探测事件被 Dispatcher 持续消费，30 分钟运行 Outbox 积压峰值仅 2，`published` 随写入增长（+708），说明 Outbox → Inbox 链路在持续负载下可用。
3. **句柄与任务**：句柄数在预热后回落并保持 211 恒定，asyncio 任务数恒为 4，未观察到任务或句柄泄漏。
4. **内存（需要跟踪）**：5 分钟运行工作集从约 178 MB 升至约 203 MB，30 分钟运行进一步升至 220.91 MB；稳定窗口内仍增长 16.80 MB，未见平台期。10 分钟对照（无持续写入）同样从 177.60 MB 升至 198.76 MB，说明增长不是事件写入单独造成，更可能是分配器/工作集预热，但缩短窗口无法区分“预热”与“慢速泄漏”。脚本按 32 MiB / 25% 趋势阈值判 PASS，**报告结论按 WARN 处理**，必须由 24h 运行确认（见 R-B13-2）。
5. **数据库体积**：30 分钟运行的最后一次采样（t=1770 s，已写入 708/720 条）显示 `event_outbox` 保留 708 条 `published`、`event_inbox` 保留 708 条 `processed`；数据库文件 2.93 MB、WAL 3.94 MB。`published` / `processed` 行没有清理逻辑，详见第 7 节 R-B13-1。

**短窗口结论**：生命周期、后台任务、事件链路、句柄与任务数——PASS；内存趋势——WARN（待 24h 判定）；24h 与 P1 业务范围——无证据。

## 7. 限制与已知风险

- **未执行 24h**：本轮为缩短时长取证；内存 / 句柄的慢速趋势不能直接外推到 24h，需按脚本默认参数单独排期（R-B13-3）。
- **单进程、单实例**：未覆盖多后端实例共享同一 DB 的长稳；并发场景以 B-12 压测为准。
- **未覆盖业务负载**：探测负载只写 Outbox，不运行 Agent 循环、Workflow、Tool、Provider、WebSocket 会话；这些范围仍由 B-05 / B-06 等条目负责。
- **Windows 取数路径**：内存与句柄使用 Windows API；Linux/macOS 仅提供回退实现，未在本轮验证。
- **测试环境不写日志文件**：`environment="test"` 下不落日志文件，因此本轮未测日志轮转与日志目录增长。

### R-B13-1（Medium）：事件表缺少保留清理

- `event_outbox` 行只推进到 `published`，`event_inbox` 行只推进到 `processed`；`src/` 与 `migrations/` 中未发现基于时间的清理。
- 30 分钟运行的最后一次采样显示 `event_outbox` 保留 708 条 `published`、`event_inbox` 保留 708 条 `processed`，数据库 2.93 MB + WAL 3.94 MB。按默认探测速率外推 24h 约 3.5 万条事件、约 140–150 MB。
- 长时间运行会持续增大数据库与备份体积。建议新增独立 Backlog 处理，不在 B-13 中改动生产行为。

### R-B13-2（Medium）：内存趋势未收敛

- 30 分钟运行稳定窗口仍增长 16.80 MB，全窗口 177.85 → 220.91 MB；10 分钟无持续写入对照同样增长（全窗口 +21.16 MB，稳定窗口 +5.82 MB），未见平台期。
- 说明增长并非仅由事件写入导致，但不能排除慢速泄漏，也不能在缩短窗口内证实；需在 24h 运行中复测，必要时用 `tracemalloc` / 对象计数进一步定位。B-13 不据此宣称内存无泄漏。

### R-B13-3（High）：24h 长稳尚未执行

- 当前证据只覆盖 5 分钟与 30 分钟；24h 是 Backlog 的明确验收要求，必须单独排期并以脚本默认参数产出数据。

### R-B13-4（Medium）：P1 范围无本轮证据

- B-05、B-06、B-07、B-08、B-14 均未开始，长稳也未运行 Agent / Workflow / Provider / WebSocket 负载；E13 整体可靠性结论仍不完整。

### R-B13-5（Low）：B-12 高并发长尾

- 64 写者时 Max 4.75 s，接近 `busy_timeout=5000 ms`；批量/长事务路径沿用 B-12 的有界重试方案。

## 8. 复现

```powershell
cd apps/backend
# 缩短观测（用于取证）
.\.venv\Scripts\python.exe ..\..\scripts\testing\long_run_stability.py ^
    --duration-seconds 300 --sample-interval 10 --workload-interval 2

# 30 分钟延长观测
.\.venv\Scripts\python.exe ..\..\scripts\testing\long_run_stability.py ^
    --duration-seconds 1800 --sample-interval 30 --workload-interval 5 ^
    --output ..\..\artifacts\long-run-stability-extended.json

# 10 分钟无持续负载对照
.\.venv\Scripts\python.exe ..\..\scripts\testing\long_run_stability.py ^
    --duration-seconds 600 --sample-interval 30 --workload-interval 3600 ^
    --output ..\..\artifacts\long-run-stability-baseline.json

# 24h（待排期）
.\.venv\Scripts\python.exe ..\..\scripts\testing\long_run_stability.py
```

退出码：0 = PASS / WARN，1 = FAIL。原始样本（含每次采样的内存、句柄、任务、健康、积压与 DB 体积）写入 `artifacts/long-run-stability*.json`，可用于复查趋势。

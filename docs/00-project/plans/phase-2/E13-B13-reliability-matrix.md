# E13-B13：长稳与可靠性矩阵

> 日期：2026-12-11  
> 关联 Backlog：[B-13 长稳与可靠性矩阵](E13-backlog.md)  
> 长稳脚本：[long_run_stability.py](../../../../scripts/testing/long_run_stability.py)  
> 长稳报告：[E13-B13-long-run-stability.md](E13-B13-long-run-stability.md)  
> 原始数据：`artifacts/long-run-stability.json`、`artifacts/long-run-stability-extended.json`、`artifacts/long-run-stability-baseline.json`

## 1. 判定口径

| 结论 | 含义 |
| --- | --- |
| PASS | 本轮有可复现执行、原始数据与回归测试支撑 |
| WARN | 观测通过，但存在需要跟踪的趋势或明确限制 |
| NO EVIDENCE | 本轮未执行或未覆盖，**不计为 PASS**（E13 原则：UNKNOWN / SKIPPED / 未执行不得视为 PASSED） |

本轮执行的是**缩短时长**长稳观测，不是 24h 结论。24h 运行仍待排期，矩阵中凡依赖长时长的结论都标注为短窗口或待执行。

## 2. 覆盖范围

本轮长稳脚本使用真实装配入口 `create_app()` + `app.state.lifecycle.lifespan(app)`，覆盖：

- 生命周期启动、健康检查、优雅关闭与 `ShutdownReport`；
- SQLite WAL 数据库、迁移、完整性检查；
- `BackgroundTaskManager` 托管任务（探测写入任务）与关闭取消；
- `event_outbox → EventDispatcher → event_inbox` 完整投递链路；
- Outbox 积压、已发布增长、数据库 / WAL / SHM 文件大小；
- 进程内存（Windows 工作集）、句柄数、线程数、asyncio 任务数；
- Bridge 指标（`BridgeMetrics`）与诊断数据源。

**未覆盖**（见第 5 节缺口）：

- Agent Runtime 真实执行循环、预算结算、实例 START/RESUME 长时并发；
- Workflow 实例执行与中断恢复；
- Tool 执行、UNKNOWN / 超时与副作用；
- Model Provider 超时与重试；
- WebSocket / Editor Bridge 连接抖动与断线重连（本轮无连接负载，`connections=0`）；
- Godot Editor 插件进程内生命周期；
- 安装、升级、迁移失败与备份恢复；
- CI/CD 门禁与多进程/多实例长稳。

## 3. 本轮长稳数据摘要

### 3.1 5 分钟观测（`artifacts/long-run-stability.json`）

| 项 | 值 |
| --- | --- |
| 时长 / 采样 | 300 s / 10 s × 30 次 |
| 探测负载 | 每 2 s 写入 2 条 `stability.probe`，共 300 条 |
| 内存（稳定窗口） | 188.21 MB → 198.68 MB，+10.46 MB（阈值 47.05 MB） |
| 句柄（稳定窗口） | 220 → 212，-8（阈值 50） |
| asyncio 任务（稳定窗口） | 4 → 4，0（阈值 10） |
| Outbox 积压峰值 | 0（pending 0 / failed 0） |
| 事件投递 | 写入 300 条，`published` 增长 290 |
| 健康检查 | 30/30 次 HEALTHY |
| 后台任务失败 | 0 |
| 关闭报告 | `SUCCESS`，5 个步骤全部成功，耗时 77 ms，`failed_task_count=0` |
| 最终受管任务 | active 0、裸任务 0 |
| 脚本判定 | PASS |

### 3.2 30 分钟延长观测（`artifacts/long-run-stability-extended.json`）

| 项 | 值 |
| --- | --- |
| 时长 / 采样 | 1800 s / 30 s × 60 次 |
| 探测负载 | 每 5 s 写入 2 条 `stability.probe`，共 720 条 |
| 内存（稳定窗口） | 195.16 MB → 211.96 MB，+16.80 MB（阈值 48.79 MB）；全窗口 177.85 → 220.91 MB |
| 句柄（稳定窗口） | 211 → 211，0（阈值 50） |
| asyncio 任务（稳定窗口） | 4 → 4，0（阈值 10） |
| Outbox 积压峰值 | 2（pending 2 / failed 0） |
| 事件投递 | 写入 720 条，`published` 增长 708 |
| 健康检查 | 60/60 次 HEALTHY |
| 后台任务失败 | 0 |
| 关闭报告 | `SUCCESS`，82 ms，`failed_task_count=0`，`incomplete=false` |
| 最终受管任务 | active 0、裸任务 0 |
| 脚本判定 | PASS（内存趋势另见 R-B13-2） |

### 3.3 10 分钟无持续负载对照（`artifacts/long-run-stability-baseline.json`）

| 项 | 值 |
| --- | --- |
| 时长 / 采样 | 600 s / 30 s × 20 次 |
| 探测负载 | 仅启动时写入 2 条，之后无持续写入 |
| 内存（稳定窗口） | 188.75 MB → 194.57 MB，+5.82 MB；全窗口 177.60 → 198.76 MB |
| 句柄 / 线程 | 212 → 211；线程预热后恒定 5 |
| asyncio 任务 | 4 → 4 |
| 健康检查 | 20/20 HEALTHY |
| 关闭报告 | `SUCCESS` |

对照结论：无持续写入时内存仍单调增长，说明增长不是事件写入单独造成；两个窗口都未收敛，内存结论仍为 WARN（R-B13-2）。

### 3.4 与 B-12 的关系

- B-12 并发压测（[报告](E13-B12-sqlite-concurrency.md)）证明 1～64 并发写者、单/多进程共享同一 DB 文件时基线 `SQLITE_BUSY=0`；
- 本轮长稳使用单连接池、低速率写入，**不重复验证高并发**，只验证持续运行下的积压、句柄与生命周期；
- 两者共同支撑「SQLite 基线可靠」，但都不覆盖长事务持锁与 WAL checkpoint 极端场景。

## 4. Reliability Matrix

### 4.1 模块级矩阵

| 模块 / 范围 | 关键可靠性维度 | 本轮证据 | 结论 | 缺口 |
| --- | --- | --- | --- | --- |
| Backend Core / Lifecycle | 启动顺序、失败回滚、关闭顺序、关闭降级 | 5/30 分钟真实 lifespan：关闭步骤全部 SUCCESS、无降级；相关 42 个回归测试通过 | 短窗口 PASS | 24h 未执行；进程信号与 uvicorn 级关闭未覆盖 |
| 进程资源 | 内存、句柄、asyncio 任务泄漏 | 句柄 211 恒定、任务 4 恒定；30 分钟内存稳定窗口 +16.80 MB，未收敛 | 句柄/任务 PASS；内存 WARN | 24h 未执行（R-B13-2、R-B13-3） |
| Database / SQLite | WAL、完整性、并发写 | 90 次采样健康检查 HEALTHY（含 `integrity_check=ok`）；B-12 基线 0 BUSY | PASS（基线） | 64 写者长尾接近 `busy_timeout`；极端 checkpoint / 长事务未覆盖 |
| Task System | 后台任务托管、取消、失败观测 | 探测任务登记后稳定运行；关闭后 active 0、无失败记录；B-01 相关单测/集成测试通过 | 短窗口 PASS | Agent runner 长时运行未覆盖 |
| Event / Outbox / Inbox | 积压、投递推进、幂等 | 积压峰值 2；写入 720 条，published 增长 708；Dispatcher 持续运行 | PASS（投递链路） | 已发布 / 已处理行无保留清理（见 R-B13-1）；崩溃恢复依赖 B-06 |
| Agent Runtime | 实例互斥、幂等启动、预算 | 仅 B-02 单测/集成测试通过；长稳未运行 Agent 循环 | 测试 PASS / 长稳 NO EVIDENCE | 真实 Agent 长时并发与故障恢复未验证 |
| Workflow Engine | 中断恢复、节点重试 | 无本轮证据 | NO EVIDENCE | 归属 B-06 |
| Tool System | UNKNOWN / 超时 / 副作用 | 无本轮证据 | NO EVIDENCE | 归属 B-05 |
| Model Provider Gateway | 超时、异常、限流 | 长稳未调用 Provider | NO EVIDENCE | 需 Provider 故障注入 |
| Project Intelligence | 索引、隔离、一致性 | 无本轮证据 | NO EVIDENCE | 未进入本轮 Backlog |
| Godot Editor Plugin | 插件生命周期、桥接 | 本轮未启动 Godot；`bridge.connections=0` | NO EVIDENCE（本轮） | 历史 P6 验收不等同本轮长稳 |
| WebSocket / Editor Bridge | 断线重连、fencing、事件确认 | 指标可采集，但无连接负载 | NO EVIDENCE | 归属 B-06 |
| Verification / QA | 证据完整性与门禁 | B-10：探针用例数断言 + SHA 绑定证据上传，远端 4 个 artifact 均存在 | PASS（证据门禁） | 视觉/音频人工验收不在范围 |
| Build / Release | 构建可重复、产物完整 | B-11：PyInstaller + Inno Setup 构建与安装布局断言通过 | PASS（构建/布局） | 远端 CI 已确认（run 48738325006） |
| Installer / Updater | 安装、升级、回滚、备份恢复 | B-11：静默安装、迁移 `000035`、`/health` HEALTHY、卸载保留数据 | PASS（安装/卸载） | 升级与回滚见 B-14 |
| CI/CD | 质量门禁与证据归档 | B-09/B-10/B-11：4 个 job 全绿（run 48738325006） | PASS | 24h 长稳见 B-13 |

### 4.2 Backlog 证据映射

| ID | 状态 | 本轮可引用的证据 | 说明 |
| --- | --- | --- | --- |
| B-01 | ✅ 已完成（2026-12-09） | [test_background_tasks.py](../../../../apps/backend/tests/unit/test_background_tasks.py)、[test_background_tasks_lifecycle.py](../../../../apps/backend/tests/integration/test_background_tasks_lifecycle.py)；5/30 分钟长稳关闭后 active 0 | 令牌 |
| B-02 | ✅ 已完成（2026-12-09） | [test_e13_instance_mutex.py](../../../../apps/backend/tests/integration/test_e13_instance_mutex.py) 通过 | 仅测试证据，长稳未跑 Agent |
| B-03 | ✅ 已完成（2026-12-11） | [test_shutdown_report.py](../../../../apps/backend/tests/unit/test_shutdown_report.py)、[test_health_service.py](../../../../apps/backend/tests/unit/test_health_service.py)；5/30 分钟运行关闭报告全 SUCCESS | 令牌 |
| B-04 | ✅ 已完成（2026-12-11） | [test_shutdown_hot_path_concurrency.py](../../../../apps/backend/tests/integration/test_shutdown_hot_path_concurrency.py) 本轮通过；Backlog 记录 20 轮稳定 | 令牌 |
| B-05 | 待开始 | 无 | Tool 故障注入未执行 |
| B-06 | 待开始 | 无 | 断线重连 / 恢复未执行 |
| B-07 | 待开始 | 无 | 安全回归未执行 |
| B-08 | 待开始 | 无 | 更新签名未评估 |
| B-09 | ✅ 已完成（2026-12-11） | [E13-B09-ci-godot-gate.md](E13-B09-ci-godot-gate.md)；CI `ci-report`、`godot-probe-evidence` | 远端 `Backend checks` / `Godot plugin checks` PASS |
| B-10 | ✅ 已完成（2026-12-11） | [E13-B10-evidence-probe-gate.md](E13-B10-evidence-probe-gate.md)；4 个证据 artifact | 远端证据上传与用例数断言通过 |
| B-11 | ✅ 已完成（2026-12-11） | [E13-B11-installer-docs-gate.md](E13-B11-installer-docs-gate.md)；`installer-smoke-evidence`、`doc-links-report` | 远端 4 个 job 全绿（run 48738325006） |
| B-12 | ✅ 已完成（2026-12-11） | [E13-B12-sqlite-concurrency.md](E13-B12-sqlite-concurrency.md)，基线 0 BUSY | 令牌 |
| B-13 | 进行中 | 本矩阵 + [长稳报告](E13-B13-long-run-stability.md) | 缩短时长，24h 未执行 |
| B-14 | 待开始 | 无 | 迁移失败 / 备份恢复未演练 |
| B-15 | 待开始 | 无 | 证据归档未完成 |

## 5. 已知风险与缺口

### R-B13-1（Medium）：`event_outbox` / `event_inbox` 缺少保留清理

- 现象：`event_outbox` 仅把行推进到 `published`，`event_inbox` 仅推进到 `processed`；检索 `src/` 与 `migrations/` 未发现任何基于时间的清理逻辑。
- 影响：已发布 / 已处理行只增不减，长期运行会持续放大数据库体积与备份耗时，也增加维护窗口压力。
- 本轮证据：30 分钟运行最后一次采样（t=1770 s，已写入 708/720 条）显示 `event_outbox` 保留 708 条 `published`、`event_inbox` 保留 708 条 `processed`，数据库 2.93 MB + WAL 3.94 MB；按默认探测速率外推 24h 约 3.5 万条、约 140–150 MB。
- 建议：新增独立 Backlog（事件保留清理任务，参照 `bridge_event_retention_days` / `chat_retention_days` 的既有实现），**B-13 不擅自改生产行为**。

### R-B13-2（Medium）：内存趋势未收敛

- 30 分钟运行稳定窗口内存 195.16 MB → 211.96 MB（+16.80 MB），全窗口 177.85 → 220.91 MB；10 分钟无持续写入对照同样增长（全窗口 177.60 → 198.76 MB，稳定窗口 +5.82 MB），均未见平台期。
- 增长不是事件写入单独造成，可能来自 Python 分配器预热/碎片与 Windows 工作集扩张；但缩短窗口无法区分“预热”与“慢速泄漏”，需 24h 复测，必要时用 `tracemalloc` 定位。B-13 不宣称内存无泄漏。

### R-B13-3（High）：24h 长稳尚未执行

- 本轮仅执行 5 分钟与 30 分钟观测；内存、句柄、WAL 的慢速趋势在短窗口内不能完全外推。
- 需要按脚本默认参数（`--duration-seconds 86400`）在独立环境排期执行，并以产出的 JSON 作为 24h 结论。

### R-B13-4（Medium）：P1 故障恢复与安全范围无本轮证据

- B-05、B-06、B-07、B-08、B-14 均为「待开始」；E13 完成定义要求这些范围完成后才能给出整体 GA Reliability 结论。
- 本矩阵只对 P0 的 Lifecycle / Database / Task / Event 给出短窗口结论。

### R-B13-5（Low）：B-12 高并发长尾

- 64 写者时 Max 4.75 s，已接近 `busy_timeout=5000 ms`；真实负载低于该并发，但批量/长事务路径需要沿用 B-12 的有界重试方案。

- 64 写者时 Max 4.75 s，已接近 `busy_timeout=5000 ms`；真实负载低于该并发，但批量/长事务路径需要沿用 B-12 的有界重试方案。

## 6. 复现

```powershell
cd apps/backend
# 缩短冒烟（用于取证，不能替代 24h）
.\.venv\Scripts\python.exe ..\..\scripts\testing\long_run_stability.py ^
    --duration-seconds 300 --sample-interval 10 --workload-interval 2

# 24h 长稳（待排期）
.\.venv\Scripts\python.exe ..\..\scripts\testing\long_run_stability.py
```
